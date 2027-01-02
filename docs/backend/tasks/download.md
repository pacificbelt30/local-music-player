# ダウンロードタスク

`backend/app/tasks/download.py` — URL 解決とトラックダウンロードの Celery タスクです。

## YouTubeの取得制限と再試行

`app.services.youtube_rate` が取得方法ごとにロック、開始間隔、一時停止、制限の連続回数を管理します。APIと各ワーカーには同じ `REDIS_URL` を指定します。

- yt-dlpは通常のURL、共有URL同期、音質変更に伴う再取得、更新検証で同じ制限を共有します。曲は全体で同時に1曲、開始間隔は既定で10秒です。メタデータは別に1件ずつ処理し、曲の取得を含めyt-dlpの処理開始を最低1秒ずらします。`sleep_interval_requests=1` を使い、断片の並列取得と内部での連続再試行を抑えます。HTTP 403・429で `lmp:youtube:pause` を設定します。
- YouTube Data APIは一覧、検索、曲一覧、総再生時間、公開範囲の変更を1件ずつ処理し、ページごとに最低1秒の開始間隔を設けます。HTTP 429、利用上限や `Retry-After` を伴う403で `lmp:youtube:api:pause` を設定します。権限不足による403では一時停止しません。

各方式について、解除後1時間以内に制限が再発すると最初の待ち時間を基準に倍増させ、最大120分待ちます。より長い `Retry-After` が返った場合はその値を優先します。OAuthや端末への同期は別処理です。

実際に拒否された取得は再試行回数に含めます。順番や一時停止を待つタスクは同じタスクID・引数・再試行回数のまま再予約します。長い待ち時間は15分以内ごとにRedisを再確認します。ワーカーは先読みを抑え、遅延タスクの保持数を4に制限します。Redisでは待機後の再予約を優先し、未着手の全曲が繰り返し再予約されるのを防ぎます。以下の30・60・120秒等の再試行間隔は通常エラーの場合です。

## `resolve_url`

```python
@celery_app.task(name="app.tasks.download.resolve_url", bind=True, max_retries=2)
def resolve_url(self, url_source_id: int) -> None
```

**キュー**: `downloads`  
**最大リトライ**: 2 回（失敗時 60 秒後にリトライ）

**処理フロー**

1. `UrlSource` を DB から取得
2. `ytdlp_service.resolve_url(url)` で動画 ID リストを取得
3. `UrlSource.url_type`・`title` を更新（先頭エントリから判定、複数なら `playlist`）
4. `UrlSource.last_synced` を現在時刻で更新
5. 各動画 ID に対して（重複チェック後）:
   - `DownloadJob` を作成（status=`pending`）
   - `download_track.apply_async([job.id])` を投入
   - `celery_task_id` を保存

**重複処理**: 同じ `youtube_id` の `DownloadJob` が存在する場合はスキップ（`INSERT OR IGNORE` 相当）

---

## `download_track`

```python
@celery_app.task(name="app.tasks.download.download_track", bind=True, max_retries=3)
def download_track(self, job_id: int) -> None
```

**キュー**: `downloads`  
**最大リトライ**: 3 回（失敗時 30・60・120 秒後）

**処理フロー**

1. `DownloadJob` を DB から取得
2. 親 `UrlSource` から `audio_format`・`audio_quality` を取得（なければデフォルト: `mp3`/`192`）
3. `DownloadJob.status = "downloading"`、`started_at` を設定
4. 進捗フック定義: ダウンロード中に `job:{job_id}:progress`（TTL 300 秒）を Redis に書き込み
5. `ytdlp_service.download_track()` でダウンロード実行
   - 手動追加（単体 URL）は `DOWNLOADS_PATH/manual/` に保存
   - URL がプレイリスト/チャンネルの場合は `DOWNLOADS_PATH/{source.title}/` に保存（ファイル名安全化）
   - 保存ファイルは音声のみ（サムネイル・`.info.json` は生成しない）
6. `Track` レコードを upsert（`youtube_id` で検索、なければ新規作成）
7. `PlaylistTrack` リンクを作成（`url_source_id` がある場合）
8. `DownloadJob.status = "complete"`、`progress_pct = 100.0`、`finished_at` を設定
9. Redis の進捗キーを削除

**エラー時**

- `DownloadJob.status = "failed"`
- `error_message` に例外メッセージ（最大 500 文字）を保存
- Celery がリトライをスケジュール（指数バックオフ: 30, 60, 120 秒）

## 進捗キャッシュ

```
Redis キー: job:{job_id}:progress
値: 0.0〜100.0 の文字列
TTL: 300 秒
```

SSE エンドポイント (`/api/v1/queue/events`) がこのキーを 1 秒ごとに読み取り、フロントエンドに配信します。
