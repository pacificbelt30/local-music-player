# YouTube 連携 API

`/api/v1/youtube` — YouTube OAuth2 認証とプレイリスト同期を管理します。

## 認証方法

認証方法は 2 種類あります。

### 方法 A: ブラウザ OAuth2 フロー（推奨）

```
1. GET /api/v1/youtube/auth/url       → 認証 URL を取得
2. ブラウザを認証 URL にリダイレクト → Google OAuth 同意画面
3. GET /api/v1/youtube/auth/callback  → コールバック処理（トークン保存）
4. リダイレクト → /?youtube_auth=success
```

`YOUTUBE_CLIENT_ID` と `YOUTUBE_CLIENT_SECRET` の設定が必要です。

### 方法 B: トークン直接貼り付け

`POST /api/v1/youtube/auth/token` にアクセストークンを直接送信します。  
[Google OAuth 2.0 Playground](https://developers.google.com/oauthplayground/) などで取得したトークンを使用できます。  
Refresh Token を合わせて送信し、`YOUTUBE_CLIENT_ID` / `YOUTUBE_CLIENT_SECRET` が設定済みの場合は有効期限切れ時に自動更新されます。

## エンドポイント一覧

### OAuth2 関連

#### GET `/api/v1/youtube/auth/url`

Google OAuth2 認証 URL を返します。

**レスポンス** `200 OK`

```json
{
  "url": "https://accounts.google.com/o/oauth2/auth?..."
}
```

**エラー**

| コード | 条件 |
|--------|------|
| `400` | `YOUTUBE_CLIENT_ID` が未設定 |

---

#### POST `/api/v1/youtube/auth/token`

アクセストークン（および任意のリフレッシュトークン）を直接保存します。  
`YOUTUBE_CLIENT_ID` / `YOUTUBE_CLIENT_SECRET` が不要なため、OAuth2 リダイレクトフローを使えない環境でも認証できます。

**リクエストボディ**

```json
{
  "access_token": "ya29.xxxxxx",
  "refresh_token": "1//xxxxxx",
  "expires_in": 3600
}
```

| フィールド | 型 | 必須 | 説明 |
|-----------|-----|------|------|
| `access_token` | string | ✓ | Google OAuth2 アクセストークン |
| `refresh_token` | string | — | リフレッシュトークン（省略時は空文字列） |
| `expires_in` | integer | — | 有効期限（秒）。デフォルト: `3600` |

**動作**

- 既存のトークンレコードがあれば上書き更新（接続解除なしでトークンを差し替え可能）
- `refresh_token` が空の場合、期限切れ後の自動更新は行われない
- `scope` は `null` に設定される（ブラウザフローで取得した場合のみ scope が記録される）

**レスポンス** `200 OK`

```json
{ "ok": true }
```

---

#### GET `/api/v1/youtube/auth/callback`

OAuth2 コールバック。認可コードをアクセストークンと交換し、`YouTubeOAuthToken` に保存します。

**クエリパラメータ**

| パラメータ | 型 | 必須 | 説明 |
|-----------|-----|------|------|
| `code` | string | ✓ | Google から受け取った認可コード |

**動作**

- 既存のトークンレコードがあれば更新、なければ新規作成
- `refresh_token` はレスポンスに含まれる場合のみ更新

**レスポンス** `302` → `/?youtube_auth=success`

---

#### GET `/api/v1/youtube/auth/status`

現在の認証状態を返します。

**レスポンス** `200 OK`

```json
{
  "authenticated": true,
  "scope": "https://www.googleapis.com/auth/youtube.readonly"
}
```

---

#### DELETE `/api/v1/youtube/auth`

認証を取り消し、トークンを削除します。

**動作**

1. Google のトークン無効化 API を呼び出す（失敗しても処理継続）
2. DB から `YouTubeOAuthToken` を削除

**レスポンス** `204 No Content`

---

### プレイリスト

#### GET `/api/v1/youtube/playlists`

認証済みアカウントのプレイリスト一覧を返します。従来の呼び出しとの互換性のため、`include_durations` の既定値は `true` です。画面は `?include_durations=false` を使い、各プレイリストの曲一覧と動画情報の取得を省きます。この場合 `total_duration_secs` は `null` です。

**レスポンス** `200 OK`

```json
[
  {
    "playlist_id": "PLxxxx",
    "title": "お気に入り",
    "thumbnail_url": "https://...",
    "item_count": 42,
    "total_duration_secs": 8400,
    "privacy_status": "unlisted"
  }
]
```

`privacy_status` は `private` / `unlisted` / `public`（readonly トークンの場合は `null`）。

**エラー**

| コード | 条件 |
|--------|------|
| `401` | YouTube 認証が完了していない |
| `502` | YouTube API エラー |

#### GET `/api/v1/youtube/playlists/{playlist_id}/duration`

選択したプレイリストの総再生時間を `{"total_duration_secs": 8400}` の形式で返します。曲がない場合や長さが取得できない場合は `null` です。認証が必要です。

#### GET `/api/v1/youtube/rate`

Redisからyt-dlpの一時停止の状態を返します。YouTubeには接続しません。通常時は `{"status_code": null, "remaining_seconds": 0}` を返します。Redisに接続できないときは `503` です。

`?include_api=true` を付けると、同じ読み取りでYouTube Data APIの状態も `data_api` に含めます。以下はダウンロードと共有URLの取得を待機し、API同期が使える場合の応答です。

```json
{
  "status_code": 403,
  "remaining_seconds": 860,
  "data_api": {"status_code": null, "remaining_seconds": 0}
}
```

一覧・総再生時間の取得やURLからの同期追加など、その場でYouTubeへの接続が必要なリクエストが制限を受けると、`429` と `Retry-After` ヘッダーで再試行までの秒数を返します。公開範囲変更の権限が足りない場合は `403` を返します。

#### PATCH `/api/v1/youtube/playlists/{playlist_id}/privacy` — 公開状態の変更

プレイリストの公開状態を変更します。非公開（`private`）を限定公開（`unlisted`）へ切り替え、以降は共有URL（API不要）で同期する運用に使います。書き込みスコープ（`https://www.googleapis.com/auth/youtube`）を持つトークンが必要です。

**リクエストボディ**

```json
{ "privacy_status": "unlisted" }
```

`privacy_status` は `private` / `unlisted` / `public`（省略時は `unlisted`）。

**レスポンス** `200 OK`

```json
{ "playlist_id": "PLxxxx", "privacy_status": "unlisted" }
```

**エラー**

| コード | 条件 |
|--------|------|
| `401` | YouTube 認証が完了していない |
| `403` | トークンに書き込み権限がない（`youtube.readonly` で認証している等） |
| `502` | YouTube API エラー |

---

### 同期設定

#### GET `/api/v1/youtube/syncs`

設定済みの同期プレイリスト一覧を返します。

**レスポンス** `200 OK`

```json
[
  {
    "id": 1,
    "playlist_id": "PLxxxx",
    "playlist_name": "お気に入り",
    "audio_format": "mp3",
    "audio_quality": "192",
    "enabled": true,
    "last_synced": "2024-01-01T01:00:00",
    "created_at": "2024-01-01T00:00:00",
    "track_count": 40,
    "downloaded_count": 38
  }
]
```

---

#### POST `/api/v1/youtube/syncs` — 同期設定作成

**リクエストボディ**

```json
{
  "playlist_id": "PLxxxx",
  "playlist_name": "お気に入り",
  "audio_format": "mp3",
  "audio_quality": "192",
  "enabled": true
}
```

**動作**

- `enabled: true` の場合、即座に `sync_youtube_playlist` タスクを投入

**レスポンス** `201 Created`

**エラー**

| コード | 条件 |
|--------|------|
| `409` | 同じ `playlist_id` がすでに登録済み |

---

#### PATCH `/api/v1/youtube/syncs/{sync_id}` — 同期設定更新

`audio_format`・`audio_quality`・`enabled` を部分更新できます。

**レスポンス** `200 OK`

---

#### DELETE `/api/v1/youtube/syncs/{sync_id}` — 同期設定削除

**クエリパラメータ**

| パラメータ | 型 | デフォルト | 説明 |
|-----------|-----|-----------|------|
| `delete_files` | boolean | `false` | `true` の場合、関連ファイルと `playlists/{playlist_id}/` ディレクトリを削除 |

**レスポンス** `204 No Content`

---

#### POST `/api/v1/youtube/syncs/{sync_id}/run` — 即時同期実行

同期タスクを即座に投入します。

**レスポンス** `202 Accepted`

```json
{ "queued": true }
```

**エラー**

| コード | 条件 |
|--------|------|
| `401` | YouTube 未認証 |

---

### 同期トラック

#### GET `/api/v1/youtube/syncs/{sync_id}/tracks`

同期プレイリストのトラック一覧（`removed` 以外）をプレイリスト順に返します。

**レスポンス** `200 OK`

```json
[
  {
    "id": 1,
    "youtube_id": "dQw4w9WgXcQ",
    "title": "Never Gonna Give You Up",
    "artist": "Rick Astley",
    "position": 0,
    "status": "complete",
    "file_format": "mp3",
    "thumbnail_url": "/api/v1/youtube/syncs/tracks/1/thumbnail",
    "stream_url": "/api/v1/youtube/syncs/tracks/1/stream"
  }
]
```

---

#### GET `/api/v1/youtube/syncs/tracks/{track_id}/stream`

同期トラックの音声をストリーミングします（Range リクエスト対応）。

---

#### GET `/api/v1/youtube/syncs/tracks/{track_id}/thumbnail`

同期トラックのサムネイル画像を返します。
