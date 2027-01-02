# Docker デプロイ

Docker Compose を使った本番環境への展開方法です。

## サービス構成

`docker-compose.yml` で起動するサービスは次のとおりです。

| サービス | イメージ | 説明 |
|---------|---------|------|
| `redis` | `redis:7-alpine` | Celery ブローカー + リザルトバックエンド |
| `syncthing-init` | `busybox` | 同期先の権限設定（起動時のみ） |
| `syncthing` | `syncthing/syncthing:2.1.6` | 端末へのファイル同期 |
| `api` | `./` (ビルド) | FastAPI + 静的ファイル配信（ポート 8000） |
| `worker` | `./` (ビルド) | Celery ワーカー（downloads・scheduler キュー） |
| `playlist-worker` | `./` (ビルド) | YouTube Data API 同期専用（playlist-api キュー、並列数1） |
| `updater` | `./` (ビルド) | yt-dlp 更新と検証（updates キュー） |
| `beat` | `./` (ビルド) | Celery Beat スケジューラ |

## 起動手順

```bash
# 1. 設定ファイルをコピー
cp .env.example .env

# 2. .env を編集
#    - YouTube OAuth2 を使う場合: YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET
#    - Syncthing 連携を使う場合: SYNCTHING_URL, SYNCTHING_API_KEY

# 3. 起動
docker compose up -d --build

# 4. ログ確認
docker compose logs -f
```

既存環境の更新でも `docker compose up -d --build` で全サービスを反映します。`docker compose ps worker playlist-worker beat` で稼働を確認できます。`playlist-worker` がない場合、アカウント一覧は表示できますが、API同期の曲一覧を更新するタスクがキューに残ります。

ブラウザで `http://localhost:8000` を開きます。

## ボリューム

| ホストパス | コンテナパス | 説明 |
|-----------|------------|------|
| `./downloads` | `/downloads` | ダウンロード済み音声ファイル |
| `./data` | `/data` | SQLite データベース |
| `./frontend` | `/app/frontend` | フロントエンド静的ファイル（読み取り専用） |
| `redis-data` | — | Redis データ永続化（名前付きボリューム） |

## コンテナ内の環境変数

`env_file: .env` で `.env` を読み込みつつ、コンテナパスに合わせて以下を上書きします。

```yaml
environment:
  - REDIS_URL=redis://redis:6379/0
  - REDIS_RESULT_BACKEND=redis://redis:6379/1
  - DATABASE_URL=sqlite:////data/music.db
  - DOWNLOADS_PATH=/downloads
  - DATA_PATH=/data
```

## コマンド例

```bash
# ワーカーのログを確認
docker compose logs -f worker playlist-worker

# コンテナを再起動
docker compose restart api

# 完全停止（データは保持）
docker compose down

# データも含めて削除
docker compose down -v
```

## ポート

| ポート | サービス |
|--------|---------|
| `8000` | FastAPI（UI + API） |

## Dockerfile

リポジトリのルートをビルドコンテキストとして、Python 3.12 スリムイメージに `backend/requirements.txt` の依存関係をインストールします。`api`、`worker`、`playlist-worker`、`updater`、`beat` は同じDockerfileを使います。

## スケーリング

複数のワーカーを起動してもyt-dlpの開始間隔と同時取得数はRedisを通じて共有されます。API同期は専用のワーカーで実行します。

```bash
docker compose up -d --scale worker=3
```

Beat スケジューラは**必ず 1 インスタンスのみ**起動してください（重複実行防止）。

## LAN 内の HTTPS と OAuth

別の端末から認証する場合は、[固定ホスト名と HTTPS の構成](https.md)を利用できます。
追加の `docker-compose.https.yml` で HTTPS の入口を起動します。Google が受け付けるドメインがある場合は OAuth の戻り先にも設定できます。
ホスト名・IP からの設定生成、hosts／ルーター DNS への登録、ローカル CA の信頼設定を説明しています。
HTTPS のホスト名と OAuth の戻り先は独立して設定できます。
