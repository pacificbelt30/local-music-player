import { api } from "./api.js";

const DEFAULTS = {
  default_audio_format: "mp3",
  default_audio_quality: "192",
  flac_fallback: "none",
  flac_fallback_quality: "320",
  account_playlist_method: "url",
  youtube_download_interval_seconds: 10,
  youtube_cooldown_minutes: 15,
};
const states = new WeakMap();
function state() {
  if (!states.has(document))
    states.set(document, { values: { ...DEFAULTS }, pending: null, loaded: false, settings: null });
  return states.get(document);
}
function normalize(values) {
  const result = { ...DEFAULTS };
  for (const key of Object.keys(result)) if (values[key] != null) result[key] = values[key];
  return result;
}
export function flacPolicyDescription(options) {
  if (options?.audio_format !== "flac") return "";
  return options.flac_fallback && options.flac_fallback !== "none"
    ? "FLAC変換に失敗した場合のみ " +
        mediaDescription(options.flac_fallback, options.flac_fallback_quality) +
        " で保存します。"
    : "FLAC変換に失敗した曲は元のファイルを維持します。";
}
export function currentDownloadPreferences() {
  return { ...state().values };
}
export function loadApplicationSettings(reload = false) {
  const owner = document;
  const current = state();
  if (current.pending) return current.pending;
  if (current.settings && !reload) return Promise.resolve({ ...current.settings });
  current.pending = api
    .getSettings()
    .then((values) => {
      current.settings = { ...values };
      current.values = normalize(values);
      current.loaded = true;
      owner.dispatchEvent(
        new owner.defaultView.CustomEvent("download-preferences-changed", {
          detail: { ...current.values },
        }),
      );
      return { ...values };
    })
    .finally(() => {
      current.pending = null;
    });
  return current.pending;
}
export function loadDownloadPreferences(reload = false) {
  return loadApplicationSettings(reload).then(normalize);
}
export async function saveDownloadPreferences(values) {
  const owner = document;
  const current = state();
  const saved = await api.updateSettings(values);
  current.settings = { ...current.settings, ...saved };
  const result = normalize(current.settings);
  current.values = result;
  current.loaded = true;
  owner.dispatchEvent(
    new owner.defaultView.CustomEvent("download-preferences-changed", { detail: result }),
  );
  return result;
}
const RATES = ["96", "128", "160", "192", "224", "256", "320", "best"];
export const isAudio = (format) => ["mp3", "m4a", "flac", "ogg", "aac"].includes(format);
export function fileSize(bytes) {
  if (!bytes) return "不明";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) {
    bytes /= 1024;
    unit++;
  }
  return bytes.toLocaleString("ja-JP", { maximumFractionDigits: 1 }) + " " + units[unit];
}
export function mediaDescription(format, quality) {
  if (!format) return "";
  const name = format.toUpperCase();
  if (format === "flac") return "FLAC · 可逆圧縮";
  if (!isAudio(format)) return name + " · 動画";
  if (!quality) return name;
  return name + " · " + (quality === "best" ? "最高品質（可変）" : quality + " kbps");
}
export function fileDescription(track) {
  if (!track.file_format) return "";
  const parts = [mediaDescription(track.file_format, track.file_quality)];
  if (track.file_bitrate_kbps && String(track.file_bitrate_kbps) !== track.file_quality) {
    parts.push("実測 " + track.file_bitrate_kbps + " kbps");
  }
  if (track.fallback_from === "flac") parts.push("FLACから代替保存");
  return parts.join(" · ");
}
export function prepareQuality(select) {
  if (select.dataset.rates) return;
  const current = select.value || "192";
  select.replaceChildren();
  for (const rate of RATES) {
    const label = rate === "best" ? "最高品質（可変）" : rate + " kbps";
    select.add(new select.ownerDocument.defaultView.Option(label, rate));
  }
  select.value = current;
  select.dataset.rates = "1";
}
export function updateQuality(format, select, hint) {
  prepareQuality(select);
  const flac = format === "flac";
  const fixed = flac || !isAudio(format);
  const best = select.querySelector('option[value="best"]');
  best.textContent = flac ? "可逆圧縮" : fixed ? "動画の音声を維持" : "最高品質（可変）";
  if (fixed) {
    if (select.dataset.fixed !== "1") select.dataset.previous = select.value;
    select.value = "best";
  } else if (select.dataset.fixed === "1" && select.value === "best" && select.dataset.previous) {
    select.value = select.dataset.previous;
  }
  select.dataset.fixed = fixed ? "1" : "0";
  select.disabled = fixed;
  if (hint)
    hint.textContent = flac
      ? "FLACは取得した音源を可逆圧縮します。元の圧縮で失われた音は戻らず、ファイルは大きくなります。"
      : fixed
        ? "動画は音声のビットレートを変更しません。"
        : "ビットレートは保存時の目標値です。元音源を超える音質にはなりません。";
}
export function setMedia(format, quality, value, rate, hint) {
  prepareQuality(quality);
  format.value = value;
  quality.value = rate;
  delete quality.dataset.fixed;
  updateQuality(format.value, quality, hint);
}
export function bindMediaDefaults(format, quality, summary, status) {
  let custom = false;
  prepareQuality(quality);
  const describe = () => {
    updateQuality(format.value, quality);
    summary.textContent = mediaDescription(format.value, quality.value);
  };
  const apply = (values) => {
    if (!custom) {
      setMedia(format, quality, values.default_audio_format, values.default_audio_quality);
    }
    describe();
    if (status) status.textContent = "";
  };
  for (const control of [format, quality])
    control.addEventListener("change", () => {
      custom = true;
      describe();
    });
  document.addEventListener("download-preferences-changed", (event) => apply(event.detail));
  apply(currentDownloadPreferences());
  loadDownloadPreferences()
    .then(apply)
    .catch((error) => {
      if (status)
        status.textContent = "設定を取得できませんでした。追加時に再確認します: " + error.message;
    });
}
