# トラックライブラリ API

`/api/v1/tracks` — ダウンロード済みトラックの検索・取得・編集・削除を提供します。

## レスポンス形式 (TrackResponse)

```json
{
  "id": 1,
  "youtube_id": "dQw4w9WgXcQ",
  "title": "Never Gonna Give You Up",
  "artist": "Rick Astley",
  "album": null,
  "duration_secs": 213,
  "file_format": "mp3",
  "file_quality": "192",
  "file_bitrate_kbps": 192,
  "fallback_from": null,
  "redownload_status": null,
  "file_size_bytes": 5120000,
  "added_at": "2024-01-01T00:00:00",
  "last_played_at": null,
  "play_count": 0,
  "stream_url": "http://localhost:8000/api/v1/stream/1",
  "thumbnail_url": "http://localhost:8000/api/v1/thumbnails/1",
  "download_url": "http://localhost:8000/api/v1/files/1/download"
}
```

`stream_url`・`thumbnail_url`・`download_url` はリクエストのベース URL から動的に生成されます。

## エンドポイント

### GET `/api/v1/tracks` — トラック一覧・検索

**クエリパラメータ**

| パラメータ | 型 | デフォルト | 説明 |
|-----------|-----|-----------|------|
| `search` | string | — | タイトルまたはアーティスト名で部分一致検索（大文字小文字区別なし） |
| `artist` | string | — | アーティスト名でフィルタ（部分一致） |
| `sort` | string | `added_at` | ソートカラム（`Track` の任意カラム名） |
| `limit` | integer | `50` | 最大取得件数 |
| `offset` | integer | `0` | スキップ件数（ページネーション） |
| `ids` | integer[] | — | 対象IDを最大200件まで指定。例 `?ids=2&ids=9` |

**動作**

- `search` と `artist` は AND 条件で組み合わせ可能
- ソートは指定カラムの降順

**レスポンス** `200 OK` — `TrackResponse` の配列

---

### GET `/api/v1/tracks/{track_id}` — トラック取得

**パスパラメータ**

| パラメータ | 説明 |
|-----------|------|
| `track_id` | トラック ID |

**レスポンス** `200 OK` — `TrackResponse`

**エラー**

| コード | 条件 |
|--------|------|
| `404` | 指定 ID のトラックが存在しない |

---

### PATCH `/api/v1/tracks/{track_id}` — トラック更新

メタデータを部分更新します。

**リクエストボディ** (`TrackUpdate`)

```json
{
  "title": "新しいタイトル",
  "artist": "新しいアーティスト",
  "album": "アルバム名"
}
```

すべてのフィールドはオプションです。指定したフィールドのみ更新されます。

**レスポンス** `200 OK` — 更新後の `TrackResponse`

**エラー**

| コード | 条件 |
|--------|------|
| `404` | 指定 ID のトラックが存在しない |

---

### DELETE `/api/v1/tracks/{track_id}` — トラック削除

DB からトラックレコードを削除します。

**パスパラメータ**

| パラメータ | 説明 |
|-----------|------|
| `track_id` | トラック ID |

**クエリパラメータ**

| パラメータ | 型 | デフォルト | 説明 |
|-----------|-----|-----------|------|
| `delete_file` | boolean | `false` | `true` の場合、音声ファイルとサムネイルもディスクから削除 |

**レスポンス** `204 No Content`

**エラー**

| コード | 条件 |
|--------|------|
| `404` | 指定 ID のトラックが存在しない |


## 保存済みの音声を再取得 {#redownload}

### POST `/api/v1/workspace/redownload/preview`

```json
{
  "library": true,
  "sync_ids": [3, 4],
  "audio_format": "mp3",
  "audio_quality": "320",
  "force": false
}
```

`library` は「ファイル」の全楽曲、`sync_ids` は対象の同期プレイリストを指定します。個別指定には `track_ids` または `sync_track_ids` を使います。各リストは最大500件です。同じ種類の全体指定と個別指定は併用できません。音声形式は `mp3`、`flac`、`m4a`、`aac`、`ogg` に対応します。`force` を有効にすると保存済みの形式と品質が同じ曲も含みます。

`redownload_count`、うちライブラリの件数 `library_count`、`existing_bytes`、同じ形式で設定値が下がる件数 `lower_quality_count`、FLACの代替形式を使うと設定値が下がる件数 `fallback_lower_quality_count`、品質不明件数 `unknown_quality_count`、同一設定による除外件数 `same_count`、その他の除外件数 `excluded_count`、最大3曲の `examples` を返します。`options` はFLACの代替設定を含む実行時の条件です。該当曲がない場合は `token` が `null` になります。

### POST `/api/v1/workspace/redownload/apply`

確認結果の `token` をJSONオブジェクトの同名フィールドで渡します。15分以内に実行してください。対象や設定が変わった場合はHTTP 409を返します。結果の `queued` と `dispatch_errors` はキュー登録の成功・失敗件数です。同じトークンで再送しても重複登録しません。

`GET /api/v1/tracks` の `redownload_status` は再取得中に `pending` または `downloading`、失敗時は `failed`、正常終了後は `null` です。同期曲は通常の `status` を使用します。`file_format` と `file_quality` は実際の保存形式とエンコード設定、`file_bitrate_kbps` は取得できた場合の音声ストリームのビットレートです。代替保存時は `fallback_from` が `flac` になります。
