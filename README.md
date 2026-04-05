# Scholar Alert → PDF保存 → Slack要約 パイプライン

やること:
- GmailでGoogle Scholarアラートを読む
- 1通に複数ある論文URLを個別案件として抽出
- PDFを取れるものは保存
- ルートCSVで採番・管理
- OpenClawローカル要約APIで日本語要約
- 直fetchで本文が取りづらいページはTavily Extractで補完
- Slackに1論文1投稿（PDF添付 + 箇条書き）

## ディレクトリ構成

- 保存先ルート: `./papers` または `PAPERS_ROOT` で指定したディレクトリ
- 日付フォルダ: `YYYY-MM-DD/`
- 管理CSV: `papers_index.csv`
- 状態: `state.json`
- Gmail OAuth設定: `config/`

## 初回セットアップ

1. conda 環境作成
```bash
cd /path/to/scholar_pipeline
conda env create -f environment.yml
source <conda-install>/etc/profile.d/conda.sh
conda activate scholar-pipeline
```

2. `.env` を作成
```bash
cp .env.example .env
```

3. Google Cloud で Gmail API を有効化し、OAuthクライアントを作成
   - 種別: Desktop app
   - `credentials.json` を `scholar_pipeline/config/credentials.json` に置く

4. 初回認可
```bash
cd /path/to/scholar_pipeline
./run.sh auth-gmail
```

5. 疎通確認
```bash
cd /path/to/scholar_pipeline
./run.sh run-once --dry-run
```

6. Slack設定
   - 新設チャネルを作る
   - OpenClawのSlack Botをそのチャネルに招待する
   - そのチャネルIDを `.env` の `SLACK_CHANNEL_ID` に書く
   - 必要なら `SLACK_BOT_TOKEN` を入れる（OpenClaw設定トークンを使うなら別途配線）

7. Tavily設定（推奨）
   - TavilyのAPIキーを取得する
   - `.env` の `TAVILY_API_KEY` に設定する
   - anti-bot気味 / JS依存 / 本文抽出が崩れやすいページでフォールバックとして使われる

## CSVカラム

- `id`
- `date`
- `gmail_message_id`
- `paper_url`
- `resolved_url`
- `title`
- `authors`
- `year`
- `source`
- `doi`
- `pdf_path`
- `status`
- `three_line_summary`
- `summary_100ja`
- `background`
- `problem`
- `method`
- `method_note`
- `evaluation`
- `future_work`
- `slack_ts`
- `created_at`

## 実行モード

- `auth-gmail`: Gmail OAuth認可
- `run-once`: 1回処理
- `run-once --dry-run`: 保存/投稿せず確認

## 定期実行

1日1回の実行は OpenClaw cron で設定できる。
デフォルトでは JST 09:00 に走るよう、同梱のセットアップスクリプトを使う。

```bash
cd /path/to/scholar_pipeline
chmod +x setup_daily_cron.sh
./setup_daily_cron.sh
```

別時刻にしたい場合は cron 式を引数で渡す。
例: 毎日 06:30 JST

```bash
./setup_daily_cron.sh '30 6 * * *'
```

登録されるジョブの名前は `scholar-pipeline-daily`。
中では `./run.sh run-once` を実行し、新着 Gmail メッセージだけを処理する。
成功時はパイプライン本体が Slack 投稿を担当するので、cron 側は追加通知しない。

確認コマンド:
```bash
openclaw cron list
openclaw cron runs --id <job-id>
openclaw cron run <job-id>
```

## 運用メモ

- Gmail OAuth トークンが失効すると処理は止まる。その場合は再認可する。
```bash
cd /path/to/scholar_pipeline
./run.sh auth-gmail
```
- `run-once` は `state.json` の `processed_message_ids` を見て未処理メールだけを扱う。
- scheduler は OpenClaw Gateway 上で動くので、Gateway を常駐させておく。
- 要約元は `status` に `summary:pdf` / `summary:html` / `summary:tavily` の形で残る。
- Tavilyが未設定でも動くが、その場合は従来どおり直fetch/PDFベースで処理する。
