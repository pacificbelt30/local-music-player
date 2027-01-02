const BASE = "/api/v1";

async function request(method, path, body, signal) {
  const opts = { method, headers: {} };
  if (signal) opts.signal = signal;
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(BASE + path, opts);
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    const detail = Array.isArray(err.detail) ? err.detail.map(item => item.msg).join(" / ") : err.detail;
    const error = new Error(detail || res.statusText);
    error.status = res.status;
    if (res.status === 429 && typeof document !== "undefined")
      document.dispatchEvent(new document.defaultView.Event("youtube-rate-changed"));
    throw error;
  }
  if (res.status === 204) return null;
  return res.json();
}

export const api = {
  workspace: (method, path, payload) => request(method, "/workspace" + path, payload),
  // URLs
  addUrl: (payload) => request("POST", "/urls", payload),
  listUrls: () => request("GET", "/urls"),
  deleteUrl: (id, deleteFiles = false) => request("DELETE", `/urls/${id}?delete_files=${deleteFiles}`),

  // Queue
  listQueue: (status) => request("GET", "/queue" + (status ? `?status=${status}` : "")),
  cancelJob: (id) => request("DELETE", `/queue/${id}`),
  retryJob: (id) => request("POST", `/queue/${id}/retry`),

  // Tracks
  listTracks: (params = {}, { signal } = {}) => {
    const { ids, ...filters } = params;
    const query = new URLSearchParams(filters);
    for (const id of ids || []) query.append("ids", id);
    const q = query.toString();
    return request("GET", "/tracks" + (q ? "?" + q : ""), undefined, signal);
  },
  updateTrack: (id, data) => request("PATCH", `/tracks/${id}`, data),
  deleteTrack: (id, deleteFile = false) => request("DELETE", `/tracks/${id}?delete_file=${deleteFile}`),

  // Syncthing
  syncthingStatus: () => request("GET", "/syncthing/status"),
  syncthingGetConfig: () => request("GET", "/syncthing/config"),
  syncthingUpdateConfig: (payload) => request("PATCH", "/syncthing/config", payload),
  syncthingTestConfig: (payload) => request("POST", "/syncthing/config/test", payload),
  syncthingListFolders: () => request("GET", "/syncthing/folders"),
  syncthingListDevices: () => request("GET", "/syncthing/devices"),
  syncthingRescanFolder: (folderId) => request("POST", `/syncthing/folders/${encodeURIComponent(folderId)}/rescan`),

  // Health
  health: () => request("GET", "/health"),

  // YouTube Auth
  youtubeAuthUrl: () => request("GET", "/youtube/auth/url"),
  youtubeAuthCheck: () => request("POST", "/youtube/auth/check"),
  youtubeAuthStatus: () => request("GET", "/youtube/auth/status"),
  youtubeRevokeAuth: () => request("DELETE", "/youtube/auth"),
  youtubeSetToken: (payload) => request("POST", "/youtube/auth/token", payload),

  // YouTube Playlists (account)
  youtubeRate: () => request("GET", "/youtube/rate?include_api=true"),
  youtubeListAccountPlaylists: () => request("GET", "/youtube/playlists?include_durations=false"),
  youtubePlaylistDuration: (id) => request("GET", `/youtube/playlists/${encodeURIComponent(id)}/duration`),
  youtubeSetPlaylistPrivacy: (playlistId, privacyStatus) =>
    request("PATCH", `/youtube/playlists/${encodeURIComponent(playlistId)}/privacy`, { privacy_status: privacyStatus }),

  // YouTube Sync configs
  youtubeListSyncs: () => request("GET", "/youtube/syncs"),
  youtubeCreateSync: (payload) => request("POST", "/youtube/syncs", payload),
  youtubeUpdateSync: (id, payload) => request("PATCH", `/youtube/syncs/${id}`, payload),
  youtubeDeleteSync: (id, deleteFiles = false) => request("DELETE", `/youtube/syncs/${id}?delete_files=${deleteFiles}`),
  youtubeSyncNow: (id) => request("POST", `/youtube/syncs/${id}/run`),

  // YouTube Sync tracks
  youtubeListSyncTracks: (syncId) => request("GET", `/youtube/syncs/${syncId}/tracks`),
  youtubeSyncTrackPage: (syncId, params = {}, signal) => request("GET", `/youtube/syncs/${syncId}/tracks/page?${new URLSearchParams(params)}`, undefined, signal),

  // Settings
  getSettings: () => request("GET", "/settings"),
  updateSettings: (payload) => request("PATCH", "/settings", payload),
  ytdlpStatus: () => request("GET", "/ytdlp"),
  ytdlpConfigure: (payload) => request("PATCH", "/ytdlp/config", payload),
  ytdlpCheck: () => request("POST", "/ytdlp/check"),
  ytdlpRollback: () => request("POST", "/ytdlp/rollback"),

  // Debug / monitoring
  getDebug: () => request("GET", "/debug"),
};

// SSE for queue progress
export function subscribeQueueEvents(onData) {
  const es = new EventSource(BASE + "/queue/events");
  es.onmessage = (e) => {
    try { onData(JSON.parse(e.data)); } catch {}
  };
  es.onerror = () => {};
  return es;
}
