# Scholar Pipeline - Developer Guide

## 概要

Scholar Pipeline は、Google Scholar のメールアラートを自動的に監視し、論文のURLを抽出、PDFをダウンロード、日本語要約を生成してSlackに投稿するシステムです。OpenClaw のcron機能で毎日実行されることを想定しています。

### 主な機能
- Gmail API を使用したScholarアラートの自動取得
- 論文URLの抽出とPDFダウンロード
- 複数ソースからのテキスト抽出（PDF、HTML、Tavily API）
- OpenClaw AI を使用した日本語要約生成
- Slack へのフォーマットされた投稿
- CSVベースの論文管理と状態管理

## システムアーキテクチャ

### 全体構成
```
Gmail Scholar Alerts 
  ↓ (Extract email body)
Parse Scholar Entries or Fallback URLs
  ↓ (Normalize and deduplicate)
Per-URL Processing
  ├─ Find PDF Link (direct fetch + metadata extraction)
  ├─ Download PDF (if available)
  ├─ Extract PDF Text (first 12 pages)
  ├─ Fallback to HTML extraction via Tavily API (for anti-bot/JS sites)
  ├─ Extract metadata (title, authors, DOI, year, source)
  └─ Choose best text source (PDF > Tavily > HTML)
  ↓
Summarize with OpenClaw AI
  ├─ Input: extracted text + metadata
  └─ Output: JSON with structured sections
  ↓
Store & Post
  ├─ Append to CSV (papers_index.csv)
  ├─ Upload PDF to Slack
  └─ Post formatted message to channel
  ↓
State Management
  ├─ Track processed_message_ids
  ├─ Track processed_urls (prevent re-processing)
  └─ Track next_id (sequential paper IDs)
```

### コアコンポーネント

1. **Gmail Integration** (`app.py` L1-L150)
   - OAuth2 認証フロー
   - トークンキャッシュ (`config/token.json`)
   - クエリベースのフィルタリング（デフォルト: `from:(scholaralerts-noreply@google.com) newer_than:30d`）
   - Base64 デコードとマルチパートMIME処理

2. **URL Extraction Engine** (`app.py` L180-L260)
   - Scholarフォーマットパーサー: タイトル、著者、URLの抽出
   - フォールバック正規表現ベース抽出
   - URL正規化（Googleリダイレクト解除）
   - スキップリスト（Googleドメイン除外）

3. **PDF Discovery & Download** (`app.py` L310-L400)
   - 複数戦略のPDFリンク発見:
     - 直接PDFレスポンス検出
     - CSSセレクタベースリンク抽出
     - 引用メタデータ解析
   - ストリームベースダウンロード（60秒タイムアウト）
   - 検証: content-typeチェック + サイズ検証

4. **Text Extraction** (`app.py` L430-L520)
   - **PDF**: PyPDFライブラリ、12ページ制限、ページごと生テキスト抽出
   - **HTML**: BeautifulSoup パース
   - **Tavily Fallback**: APIベース抽出（アンチボット/JSレンダリングサイト用）
     - 高度抽出深度
     - Markdown形式出力
     - 20秒タイムアウト
     - チャンク抽出設定（1-5チャンク）

5. **Metadata Extraction** (`app.py` L410-L430)
   - HTMLメタタグスキャン:
     - `citation_title`, `og:title` → タイトル
     - `citation_author` （最大10著者）
     - `citation_publication_date`, `citation_date` → 年（正規表現: 19|20\d{2}）
     - `citation_doi` → DOI
     - `citation_journal_title`, `citation_conference_title` → 出典
   - フォールバック: ドメイン名

6. **AI Summarization** (`app.py` L550-L610)
   - OpenClaw ローカルチャットAPI統合（例: `http://localhost:18789/v1/chat/completions`）
   - 構造化JSON出力プロンプト（8フィールド）
   - Temperature: 0.2（決定論的）
   - 入力制限: 18,000文字
   - タイムアウト: 180秒

7. **Slack Integration** (`app.py` L615-L650)
   - ファイルアップロードv2 API（PDF添付）
   - フォーマット済みテキストメッセージ
   - Unfurl無効化（リンクプレビュー防止）
   - Slackタイムスタンプ取得

## データ構造

### CSVスキーマ (papers_index.csv)
```
id, date, gmail_message_id, paper_url, resolved_url, 
title, authors, year, source, doi, pdf_path, status, 
three_line_summary, summary_100ja, background, problem, 
method, method_note, evaluation, future_work, slack_ts, created_at
```

22カラムで論文ライフサイクルを追跡。

### 状態ファイル (state.json)
```json
{
  "processed_message_ids": ["email_id1", "email_id2", ...],
  "processed_urls": ["https://url1", "https://url2", ...],
  "last_id": 42
}
```
メールとURLの重複処理防止。

### ディレクトリ構造
```
./papers/
├── papers_index.csv          (マスタートラッキング)
├── state.json                (冪等性状態)
├── YYYY-MM-DD/               (実行日ごとフォルダ)
│   ├── 00001_title.pdf       (pdf_path形式: {id:05d}_{safe_title}.pdf)
│   ├── 00002_title.pdf
│   └── ...
```

## 設定と環境変数

### Gmail設定
- `GMAIL_ACCOUNT`: 監視メールアドレス
- `GMAIL_QUERY`: メッセージフィルタリングクエリ
- `GMAIL_LABEL_PROCESSED`: Gmailラベル（未使用）

### パス設定
- `PAPERS_ROOT`: ベース保存ディレクトリ
- `CSV_PATH`: papers_index.csv 位置
- `STATE_PATH`: state.json 位置
- `CONFIG_DIR`: OAuthクレデンシャルディレクトリ

### AI要約設定
- `OPENCLAW_CHAT_URL`: ローカルAPIエンドポイント（要約必須）
- `OPENCLAW_CHAT_TOKEN`: Bearerトークン（オプション）
- `OPENCLAW_CHAT_MODEL`: モデル名（デフォルト: `openclaw:main`）

### Tavilyフォールバック抽出
- `USE_TAVILY`: 有効/無効（デフォルト: true）
- `TAVILY_API_KEY`: APIキー
- `TAVILY_EXTRACT_DEPTH`: `basic` or `advanced`（デフォルト: advanced）
- `TAVILY_FORMAT`: `markdown` or `html`（デフォルト: markdown）
- `TAVILY_EXTRACT_QUERY`: オプション検索フォーカス
- `TAVILY_CHUNKS_PER_SOURCE`: ソースごとチャンク数（1-5、デフォルト: 3）
- `TAVILY_TIMEOUT`: 秒数（デフォルト: 20）

### Slack統合
- `SLACK_BOT_TOKEN`: Slackボットトークン
- `SLACK_CHANNEL_ID`: ターゲットチャネルID

### 動作フラグ
- `DOWNLOAD_PDF`: PDFをディスク保存（デフォルト: true）
- `POST_TO_SLACK`: Slackメッセージ送信（デフォルト: true）
- `MARK_GMAIL_PROCESSED`: 処理後Gmailラベル追加（デフォルト: false、実装なし）

## 依存関係

**Python 3.11** (conda environment.yml経由)
- **google-api-python-client** ≥2.165.0 — Gmail APIバインディング
- **google-auth-oauthlib** ≥1.2.1 — OAuth2認証
- **google-auth-httplib2** ≥0.2.0 — 認証用HTTPトランスポート
- **requests** ≥2.32.3 — HTTPクライアント（PDFダウンロード、Tavily API、OpenClaw API）
- **beautifulsoup4** ≥4.13.3 — HTMLパース
- **pypdf** ≥5.4.0 — PDFテキスト抽出
- **slack_sdk** ≥3.34.0 — Slackクライアント
- **python-dateutil** ≥2.9.0 — 日付ユーティリティ（メールパース）

## 主要設計パターン

1. **ステートフル冪等性**: 
   - state.jsonでメッセージID + URL追跡
   - 再実行で既処理項目スキップ
   - cronまたは手動複数回実行安全

2. **モジュラーテキストソース優先度**:
   - PDF優先（最も信頼性高い）
   - Tavilyフォールバック（JSレンダリング/アンチボット対応）
   - HTMLフォールバック（最速）
   - 検証: `looks_readable_text()` で最小長 + 文字化け比率チェック

3. **カスケーディングメタデータ**:
   - HTMLからメタデータ抽出優先
   - Tavily抽出で貧弱HTMLメタデータ上書き
   - 高品質タイトル優先 + フォールバックロジック

4. **堅牢なエラーハンドリング**:
   - URLごとtry/catch; 失敗を`status`フィールドにログ、パイプライン停止せず
   - マルチエンコーディングメールボディデコード（utf-8 → iso-2022-jp → cp932 → latin1）
   - ステータス: `pdf_saved`, `pdf_found_dry_run`, `error:ExceptionName` など

5. **安全なファイル名**:
   - 特殊文字サニタイズ: `[\\/:*?"<>|]` → `_`
   - 長さ制限: 140文字
   - タイトル空時IDフォールバック

6. **ドライランモード**:
   - ディスク書き込み/Slack投稿除く全ステップ実行
   - 最終JSON出力で検査

## 実行方法

### エントリーポイント
メインスクリプト: `app.py`

### コマンド
```bash
./run.sh auth-gmail      # インタラクティブOAuthログイン（token.json作成）
./run.sh run-once        # 保存/投稿付き単回実行
./run.sh run-once --dry-run  # 副作用なしプレビュー
```

### 定期実行
```bash
./setup_daily_cron.sh [cron_expr] [tz]
# デフォルト: JST 09:00 (0 9 * * *)
# OpenClaw cronジョブ作成、隔離セッション + エラーレポート
```

## 注目すべき実装詳細

1. **メールパース耐性**:
   - text/plain と text/html MIMEパート対応
   - ネストMIME構造対応
   - 転送メール対応（"---------- Forwarded" マーカー検出）

2. **Scholarエントリ検出**:
   - 特定パターン検索: `<https://scholar.google.com/scholar_url?...>`
   - URL上行からタイトル読み取り
   - URL下行から著者読み取り
   - 空行または次URLマーカーで停止

3. **PDF検証**:
   - ファイルサイズチェック（`st_size > 0`）
   - content-type検証
   - テキスト抽出時charset検証

4. **要約テキスト選択ロジック**:
   - PDF ≥1200文字可読テキスト → PDF使用
   - Tavily ≥800文字可読テキスト → Tavily使用
   - HTML ≥800文字可読テキスト → HTML使用
   - それ以外 → 利用可能ソース使用

5. **プロンプトエンジニアリング**:
   - 日本語優先LLMプロンプト（カジュアルトーン、疲労軽減）
   - 推測より"unknown"明示
   - JSON専用出力パース + 正規表現フォールバック

## 出力例

### Slackメッセージフォーマット
```
*Paper Title*
著者: Author1; Author2
年 / 出典: 2026 / Journal Name
URL: https://...

*3行サマリ*
[3-line summary]

*100字要約*
- [100-char summary]
- 背景: [context]
- 課題: [problem]
- 手法: [method]
- 手法メモ: [technical note]
- 評価: [evaluation]
- 今後の展望: [future work]
- 管理ID: 42
[PDF file attachment]
```

### CSV行ステータス例
- `pdf_saved` — PDFダウンロード成功
- `pdf_found_dry_run` — PDF発見但し未ダウンロード（ドライラン）
- `url_only` — PDFなし、ウェブページメタデータのみ
- `pdf_found_dry_run|meta:tavily|summary:tavily` — 複合チェーンステップ
- `error:HttpError` — 失敗、例外タイプ捕捉

## 拡張性ポイント

1. **要約**: `summarize_with_openclaw()` を代替LLM API（Claude, GPTなど）に置き換え
2. **PDF抽出**: `extract_pdf_text()` でPyPDFを代替ライブラリ（pdfplumberなど）に置き換え
3. **Slack統合**: `post_to_slack()` をスレッド、リアクション、リッチフォーマットに拡張
4. **ストレージ**: CSVをデータベース（PostgreSQL, SQLite）に置き換え、append_csv/load_state修正
5. **URL抽出**: 非Scholarアラートメール用フォールバックパース拡張

このパイプラインは、エラーハンドリング、ステートフル冪等性、現代AI/ウェブサービス統合を考慮した、生産準備完了の堅牢なアーキテクチャです。コードベースは保守性が高く、開発者貢献に対応可能です。