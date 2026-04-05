#!/usr/bin/env python3
import argparse
import base64
import csv
import datetime as dt
import io
import json
import os
import re
import sys
import time
from dataclasses import dataclass, asdict
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader
from slack_sdk import WebClient

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
CSV_COLUMNS = [
    "id","date","gmail_message_id","paper_url","resolved_url","title","authors","year","source","doi",
    "pdf_path","status","three_line_summary","summary_100ja","background","problem","method","method_note",
    "evaluation","future_work","slack_ts","created_at"
]
URL_RE = re.compile(r"https?://[^\s<>()\[\]\"]+")
SKIP_HOSTS = {"scholar.google.com", "www.google.com", "google.com"}
PDF_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123 Safari/537.36"}
SUMMARY_KEYS = ["three_line_summary","summary_100ja","background","problem","method","method_note","evaluation","future_work"]
TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"


def load_env(path: Path):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def resolve_path(path_value: str, base_dir: Path) -> Path:
    p = Path(path_value).expanduser()
    if not p.is_absolute():
        p = (base_dir / p).resolve()
    return p


def env_bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.lower() in {"1", "true", "yes", "on"}


def ensure_csv(csv_path: Path):
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    if not csv_path.exists():
        with csv_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
            writer.writeheader()


def load_state(state_path: Path) -> dict:
    if state_path.exists():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {"processed_message_ids": [], "processed_urls": [], "last_id": 0}


def save_state(state_path: Path, state: dict):
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def next_id(state: dict) -> int:
    state["last_id"] = int(state.get("last_id", 0)) + 1
    return state["last_id"]


def build_gmail_service(config_dir: Path, interactive: bool = False):
    token_path = config_dir / "token.json"
    cred_path = config_dir / "credentials.json"
    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    elif (not creds or not creds.valid) and interactive:
        flow = InstalledAppFlow.from_client_secrets_file(str(cred_path), SCOPES)
        creds = flow.run_local_server(port=0)
        token_path.write_text(creds.to_json(), encoding="utf-8")
    elif not creds or not creds.valid:
        raise RuntimeError(f"Gmail token missing/invalid. Put credentials.json in {config_dir} and run: ./run.sh auth-gmail")
    return build("gmail", "v1", credentials=creds)


def auth_gmail(config_dir: Path):
    build_gmail_service(config_dir, interactive=True)
    print("Gmail OAuth completed.")


def decode_part_data(data: str) -> str:
    raw = base64.urlsafe_b64decode(data + "==")
    for enc in ("utf-8", "iso-2022-jp", "cp932", "latin1"):
        try:
            return raw.decode(enc)
        except Exception:
            pass
    return raw.decode("utf-8", errors="ignore")


def extract_body_parts(payload: dict) -> Tuple[str, str]:
    body_parts = []
    def walk(part: dict):
        mime = part.get("mimeType", "")
        body = part.get("body", {})
        data = body.get("data")
        if data and mime in {"text/plain", "text/html"}:
            body_parts.append((mime, decode_part_data(data)))
        for p in part.get("parts", []) or []:
            walk(p)
    walk(payload)
    text = "\n".join(content for mime, content in body_parts if mime == "text/plain")
    html = "\n".join(content for mime, content in body_parts if mime == "text/html")
    return text, html



def extract_body(payload: dict) -> str:
    text, html = extract_body_parts(payload)
    if text:
        return text
    if html:
        return BeautifulSoup(html, "html.parser").get_text("\n")
    return ""



def extract_urls_from_html(html: str) -> List[str]:
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    urls = []
    seen = set()
    for a in soup.select("a[href]"):
        href = normalize_url(a.get("href", "").strip())
        if not href:
            continue
        parsed = urlparse(href)
        if not parsed.scheme.startswith("http"):
            continue
        host = parsed.netloc.lower()
        if host in SKIP_HOSTS:
            continue
        if href not in seen:
            urls.append(href)
            seen.add(href)
    return urls


def normalize_url(url: str) -> str:
    url = url.rstrip(').,>')
    parsed = urlparse(url)
    if not parsed.scheme.startswith("http"):
        return url
    host = parsed.netloc.lower()
    if "google." in host:
        q = parse_qs(parsed.query).get("url") or parse_qs(parsed.query).get("q")
        if q:
            return unquote(q[0])
    return url


def extract_candidate_urls(text: str) -> List[str]:
    urls = [normalize_url(u) for u in URL_RE.findall(text)]
    out = []
    seen = set()
    for url in urls:
        host = urlparse(url).netloc.lower()
        if host in SKIP_HOSTS:
            continue
        if url not in seen:
            out.append(url)
            seen.add(url)
    return out


def clean_scholar_title(line: str) -> str:
    line = re.sub(r"^\[PDF\]\s*", "", line).strip()
    line = line.replace("*", "")
    return re.sub(r"\s+", " ", line).strip()


def extract_scholar_entries(text: str) -> List[dict]:
    lines = [ln.rstrip() for ln in text.splitlines()]
    entries = []
    i = 0
    while i < len(lines):
        cur = lines[i].strip()
        if not cur or cur.startswith("[image:") or cur.startswith("---------- Forwarded"):
            i += 1
            continue
        if not (cur.startswith("<https://scholar.google.com/scholar_url?") and cur.endswith(">")):
            i += 1
            continue
        title_parts = []
        k = i - 1
        while k >= 0:
            prev = lines[k].strip()
            if not prev or prev.startswith("[image:") or prev.startswith(">") or prev.startswith("To:") or prev.startswith("Subject:") or prev.startswith("Date:") or prev.startswith("From:"):
                break
            if prev.startswith("<https://"):
                break
            title_parts.append(prev)
            k -= 1
        title_parts.reverse()
        raw_url = cur[1:-1]
        paper_url = normalize_url(raw_url)
        authors_parts = []
        j = i + 1
        while j < len(lines):
            nxt = lines[j].strip()
            if not nxt:
                j += 1
                continue
            if nxt.startswith("[image:") or nxt.startswith("<https://"):
                break
            authors_parts.append(nxt)
            j += 1
            if " - " in " ".join(authors_parts):
                break
        excerpt_parts = []
        while j < len(lines):
            nxt = lines[j].strip()
            if not nxt:
                break
            if nxt.startswith("[image:") or nxt.startswith("<https://scholar.google.com/citations?") or nxt.startswith("<https://scholar.google.com/scholar_share?") or nxt.startswith("<https://scholar.google.com/scholar_url?"):
                break
            excerpt_parts.append(nxt)
            j += 1
        entries.append({
            "paper_url": paper_url,
            "title": clean_scholar_title(" ".join(title_parts)),
            "authors_line": re.sub(r"\s+", " ", " ".join(authors_parts)).strip(),
            "excerpt": " ".join(excerpt_parts).strip(),
        })
        i = j + 1
    return entries


def gmail_messages(service, query: str) -> List[dict]:
    results = service.users().messages().list(userId="me", q=query).execute()
    msgs = results.get("messages", [])
    return msgs


def get_message_detail(service, msg_id: str) -> dict:
    return service.users().messages().get(userId="me", id=msg_id, format="full").execute()


def get_header(headers: List[dict], name: str) -> str:
    for h in headers:
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def find_pdf_link(session: requests.Session, url: str) -> Tuple[Optional[str], dict]:
    r = session.get(url, headers=PDF_HEADERS, timeout=30, allow_redirects=True)
    final_url = r.url
    ct = r.headers.get("content-type", "")
    if "application/pdf" in ct or final_url.lower().endswith(".pdf"):
        return final_url, {"resolved_url": final_url, "html": None}
    soup = BeautifulSoup(r.text, "html.parser")
    selectors = [
        "a[href$='.pdf']",
        "a[href*='/pdf']",
        "meta[name='citation_pdf_url']",
        "meta[property='og:url']",
    ]
    for sel in selectors:
        node = soup.select_one(sel)
        if not node:
            continue
        href = node.get("href") or node.get("content")
        if href and ".pdf" in href:
            return urljoin(final_url, href), {"resolved_url": final_url, "html": r.text}
    return None, {"resolved_url": final_url, "html": r.text}


def try_extract_meta(html: Optional[str], url: str) -> dict:
    meta = {"title": "", "authors": "", "year": "", "source": urlparse(url).netloc, "doi": ""}
    if not html:
        return meta
    soup = BeautifulSoup(html, "html.parser")
    def metas(name):
        vals = [m.get("content", "").strip() for m in soup.select(f'meta[name="{name}"], meta[property="{name}"]') if m.get("content")]
        return vals
    title = (metas("citation_title") or metas("og:title") or [soup.title.get_text(strip=True) if soup.title else ""])[0]
    authors = "; ".join(metas("citation_author")[:10])
    year = ""
    for raw in metas("citation_publication_date") + metas("citation_date"):
        m = re.search(r"(19|20)\d{2}", raw)
        if m:
            year = m.group(0)
            break
    doi = (metas("citation_doi") or [""])[0]
    source = (metas("citation_journal_title") or metas("citation_conference_title") or [meta["source"]])[0]
    meta.update({"title": title, "authors": authors, "year": year, "source": source, "doi": doi})
    return meta


def download_pdf(session: requests.Session, pdf_url: str, dest: Path) -> bool:
    with session.get(pdf_url, headers=PDF_HEADERS, timeout=60, stream=True) as r:
        r.raise_for_status()
        if "application/pdf" not in r.headers.get("content-type", "") and not pdf_url.lower().endswith(".pdf"):
            return False
        with dest.open("wb") as f:
            for chunk in r.iter_content(65536):
                if chunk:
                    f.write(chunk)
    return dest.exists() and dest.stat().st_size > 0


def extract_pdf_text(pdf_path: Path, max_pages: int = 12) -> str:
    try:
        reader = PdfReader(str(pdf_path))
        texts = []
        for i, page in enumerate(reader.pages[:max_pages]):
            texts.append(page.extract_text() or "")
        return "\n".join(texts)
    except Exception:
        return ""


def empty_summary() -> dict:
    return {k: "" for k in SUMMARY_KEYS}


def looks_readable_text(text: str, min_length: int = 800) -> bool:
    if not text:
        return False
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) < min_length:
        return False
    mojibake_hits = sum(compact.count(ch) for ch in ["�", "\x00"])
    weird_ratio = mojibake_hits / max(len(compact), 1)
    return weird_ratio < 0.02


def is_bad_title(title: str) -> bool:
    if not title:
        return True
    t = re.sub(r"\s+", " ", title).strip().lower()
    bad = {
        "access denied",
        "just a moment...",
        "just a moment",
        "please wait...",
        "attention required! | cloudflare",
        "untitled",
    }
    if t in bad:
        return True
    return len(t) < 5


def extract_title_from_text(text: str) -> str:
    if not text:
        return ""
    lines = [re.sub(r"\s+", " ", ln).strip(" #-*\t") for ln in text.splitlines()]
    for line in lines[:30]:
        if not line:
            continue
        low = line.lower()
        if low.startswith(("title:", "authors:", "abstract", "introduction", "keywords:")):
            continue
        if is_bad_title(line):
            continue
        if len(line) > 180:
            continue
        if re.fullmatch(r"[\W\d_]+", line):
            continue
        return line
    return ""


def merge_meta(primary: dict, fallback: dict, prefer_fallback_title: bool = False) -> dict:
    out = dict(primary)
    for k, v in fallback.items():
        if not v:
            continue
        if k == "title":
            if prefer_fallback_title or is_bad_title(out.get("title", "")):
                out[k] = v
        elif not out.get(k):
            out[k] = v
    return out


def tavily_extract(url: str) -> Optional[dict]:
    api_key = os.getenv("TAVILY_API_KEY", "").strip()
    if not api_key:
        return None
    payload = {
        "urls": [url],
        "extract_depth": os.getenv("TAVILY_EXTRACT_DEPTH", "advanced").strip() or "advanced",
        "format": os.getenv("TAVILY_FORMAT", "markdown").strip() or "markdown",
        "include_images": False,
        "include_favicon": False,
        "timeout": float(os.getenv("TAVILY_TIMEOUT", "20") or "20"),
    }
    query = os.getenv("TAVILY_EXTRACT_QUERY", "").strip()
    if query:
        payload["query"] = query
        chunks = int(os.getenv("TAVILY_CHUNKS_PER_SOURCE", "3") or "3")
        payload["chunks_per_source"] = max(1, min(chunks, 5))
    r = requests.post(
        TAVILY_EXTRACT_URL,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json=payload,
        timeout=90,
    )
    r.raise_for_status()
    data = r.json()
    results = data.get("results") or []
    if not results:
        return None
    result = results[0]
    raw_content = result.get("raw_content", "") or ""
    title = result.get("title", "") or extract_title_from_text(raw_content)
    return {
        "raw_content": raw_content,
        "url": result.get("url", url) or url,
        "title": title,
    }


def choose_summary_text(pdf_text: str, html_text: str, tavily_text: str) -> Tuple[str, str]:
    if looks_readable_text(pdf_text, min_length=1200):
        return pdf_text, "pdf"
    if looks_readable_text(tavily_text, min_length=800):
        return tavily_text, "tavily"
    if looks_readable_text(html_text, min_length=800):
        return html_text, "html"
    return (tavily_text or pdf_text or html_text or ""), "fallback"


def summarize_with_openclaw(text: str, meta: dict) -> dict:
    url = os.getenv("OPENCLAW_CHAT_URL", "").strip()
    token = os.getenv("OPENCLAW_CHAT_TOKEN", "").strip()
    model = os.getenv("OPENCLAW_CHAT_MODEL", "openclaw:main").strip()
    if not url:
        return empty_summary()
    prompt = f"""
以下の論文情報・本文抜粋をもとに、日本語で読みやすく要約してください。

要件:
- まず3行サマリ
- 次に100字要約
- 次に箇条書きで: 背景 / 課題 / 手法 / 手法メモ / 評価 / 今後の展望
- 疲れている時でも読みやすい、やさしい日本語
- 一般的でない手法は『手法メモ』で一言補足
- 不明な項目は空推定しすぎず、"不明" と書く
- JSONのみ返す

想定JSON:
{{
  "three_line_summary": "...",
  "summary_100ja": "...",
  "background": "...",
  "problem": "...",
  "method": "...",
  "method_note": "...",
  "evaluation": "...",
  "future_work": "..."
}}

タイトル: {meta.get('title','')}
著者: {meta.get('authors','')}
年: {meta.get('year','')}
出典: {meta.get('source','')}
URL: {meta.get('resolved_url') or meta.get('paper_url','')}

本文抜粋:
{text[:18000]}
""".strip()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
    }
    r = requests.post(url, headers=headers, json=payload, timeout=180)
    r.raise_for_status()
    data = r.json()
    content = data["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", content, re.S)
    if not m:
        raise RuntimeError(f"Unexpected summarizer response: {content[:500]}")
    return json.loads(m.group(0))


def append_csv(csv_path: Path, row: dict):
    ensure_csv(csv_path)
    with csv_path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writerow({k: row.get(k, "") for k in CSV_COLUMNS})


def post_to_slack(row: dict, pdf_path: Optional[Path]) -> str:
    token = os.getenv("SLACK_BOT_TOKEN", "").strip()
    channel = os.getenv("SLACK_CHANNEL_ID", "").strip()
    if not token or not channel:
        return ""
    client = WebClient(token=token)
    lines = [
        f"*{row.get('title') or 'Untitled'}*",
        f"著者: {row.get('authors') or '不明'}",
        f"年 / 出典: {row.get('year') or '不明'} / {row.get('source') or '不明'}",
        f"URL: {row.get('resolved_url') or row.get('paper_url')}",
        "",
        f"*3行サマリ*\n{row.get('three_line_summary') or '不明'}",
        "",
        f"*100字要約*\n- {row.get('summary_100ja') or '不明'}",
        f"- 背景: {row.get('background') or '不明'}",
        f"- 課題: {row.get('problem') or '不明'}",
        f"- 手法: {row.get('method') or '不明'}",
        f"- 手法メモ: {row.get('method_note') or '不明'}",
        f"- 評価: {row.get('evaluation') or '不明'}",
        f"- 今後の展望: {row.get('future_work') or '不明'}",
        f"- 管理ID: {row.get('id')}",
    ]
    if pdf_path and pdf_path.exists():
        up = client.files_upload_v2(channel=channel, file=str(pdf_path), filename=pdf_path.name, title=pdf_path.name)
        resp = client.chat_postMessage(channel=channel, text="\n".join(lines), unfurl_links=False, unfurl_media=False)
    else:
        resp = client.chat_postMessage(channel=channel, text="\n".join(lines), unfurl_links=False, unfurl_media=False)
    return resp["ts"]


def safe_filename(s: str, fallback: str) -> str:
    s = re.sub(r"[\\/:*?\"<>|]", "_", (s or "").strip())
    s = re.sub(r"\s+", " ", s)
    return (s[:140] or fallback).strip()


def process_message(service, session: requests.Session, msg: dict, state: dict, papers_root: Path, csv_path: Path, dry_run: bool = False):
    detail = get_message_detail(service, msg["id"])
    payload = detail.get("payload", {})
    headers = payload.get("headers", [])
    body = extract_body(payload)
    _, html = extract_body_parts(payload)
    entries = extract_scholar_entries(body)
    if entries:
        candidates = entries
    else:
        fallback_urls = []
        seen = set()
        for u in extract_candidate_urls(body) + extract_urls_from_html(html):
            if u not in seen:
                fallback_urls.append(u)
                seen.add(u)
        candidates = [{"paper_url": u, "title": "", "authors_line": "", "excerpt": ""} for u in fallback_urls]
    if not candidates:
        return []
    processed_urls: Set[str] = set(state.get("processed_urls", []))
    rows = []
    today = dt.datetime.now().strftime("%Y-%m-%d")
    day_dir = papers_root / today
    day_dir.mkdir(parents=True, exist_ok=True)
    for entry in candidates:
        paper_url = entry["paper_url"]
        if paper_url in processed_urls:
            continue
        pid = next_id(state)
        pdf_path = None
        status = "url_only"
        resolved_url = paper_url
        meta = {"title": entry.get("title", ""), "authors": entry.get("authors_line", ""), "year": "", "source": "", "doi": ""}
        try:
            pdf_url, info = find_pdf_link(session, paper_url)
            resolved_url = info.get("resolved_url") or paper_url
            fetched_meta = try_extract_meta(info.get("html"), resolved_url)
            meta.update({k: v for k, v in fetched_meta.items() if v})
            title_base = safe_filename(meta.get("title") or f"paper_{pid}", f"paper_{pid}")
            if pdf_url and env_bool("DOWNLOAD_PDF", True) and not dry_run:
                pdf_path = day_dir / f"{pid:05d}_{title_base}.pdf"
                ok = download_pdf(session, pdf_url, pdf_path)
                status = "pdf_saved" if ok else "pdf_failed"
            elif pdf_url:
                status = "pdf_found_dry_run"
            html_text = info.get("html") or body
            pdf_text = extract_pdf_text(pdf_path) if pdf_path and pdf_path.exists() else ""
            tavily_text = ""
            use_tavily = env_bool("USE_TAVILY", True)
            if use_tavily and (not looks_readable_text(pdf_text, 1200) or not looks_readable_text(html_text, 800) or is_bad_title(meta.get("title", ""))):
                try:
                    tavily = tavily_extract(resolved_url)
                    if tavily:
                        tavily_text = tavily.get("raw_content", "")
                        resolved_url = tavily.get("url") or resolved_url
                        tavily_meta = {
                            "title": tavily.get("title", ""),
                            "authors": "",
                            "year": "",
                            "source": urlparse(resolved_url).netloc,
                            "doi": "",
                        }
                        meta = merge_meta(meta, tavily_meta, prefer_fallback_title=True)
                        if tavily_meta.get("title"):
                            status += "|meta:tavily"
                except Exception:
                    status += "|tavily_failed"
            text, text_source = choose_summary_text(pdf_text, html_text, tavily_text)
            if text_source == "tavily":
                status += "|summary:tavily"
            elif text_source == "html":
                status += "|summary:html"
            elif text_source == "pdf":
                status += "|summary:pdf"
            summary = summarize_with_openclaw(text, {**meta, "paper_url": paper_url, "resolved_url": resolved_url}) if text else empty_summary()
        except Exception as e:
            summary = empty_summary()
            status = f"error:{type(e).__name__}"
        row = {
            "id": pid,
            "date": today,
            "gmail_message_id": msg["id"],
            "paper_url": paper_url,
            "resolved_url": resolved_url,
            "title": meta.get("title", ""),
            "authors": meta.get("authors", ""),
            "year": meta.get("year", ""),
            "source": meta.get("source", ""),
            "doi": meta.get("doi", ""),
            "pdf_path": str(pdf_path) if pdf_path else "",
            "status": status,
            **summary,
            "slack_ts": "",
            "created_at": dt.datetime.now().isoformat(timespec="seconds"),
        }
        if not dry_run:
            if env_bool("POST_TO_SLACK", True):
                try:
                    row["slack_ts"] = post_to_slack(row, pdf_path)
                except Exception:
                    row["status"] += "|slack_failed"
            append_csv(csv_path, row)
        rows.append(row)
        processed_urls.add(paper_url)
    if not dry_run:
        state["processed_urls"] = sorted(processed_urls)
        processed_mids = set(state.get("processed_message_ids", []))
        processed_mids.add(msg["id"])
        state["processed_message_ids"] = sorted(processed_mids)
    return rows


def run_once(dry_run: bool = False):
    root = Path(__file__).resolve().parent
    load_env(root / ".env")
    papers_root = resolve_path(os.getenv("PAPERS_ROOT", str(root / "papers")), root)
    csv_path = resolve_path(os.getenv("CSV_PATH", str(papers_root / "papers_index.csv")), root)
    state_path = resolve_path(os.getenv("STATE_PATH", str(papers_root / "state.json")), root)
    config_dir = resolve_path(os.getenv("CONFIG_DIR", str(root / "config")), root)
    query = os.getenv("GMAIL_QUERY", "from:(scholaralerts-noreply@google.com) newer_than:30d")
    service = build_gmail_service(config_dir, interactive=False)
    state = load_state(state_path)
    session = requests.Session()
    msgs = gmail_messages(service, query)
    pending = [m for m in msgs if m["id"] not in set(state.get("processed_message_ids", []))]
    print(f"Found {len(pending)} unprocessed Gmail messages")
    all_rows = []
    for msg in pending:
        rows = process_message(service, session, msg, state, papers_root, csv_path, dry_run=dry_run)
        all_rows.extend(rows)
        save_state(state_path, state)
    print(json.dumps(all_rows, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auth-gmail")
    run = sub.add_parser("run-once")
    run.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    load_env(root / ".env")
    config_dir = resolve_path(os.getenv("CONFIG_DIR", str(root / "config")), root)
    config_dir.mkdir(parents=True, exist_ok=True)
    if args.cmd == "auth-gmail":
        auth_gmail(config_dir)
    elif args.cmd == "run-once":
        run_once(dry_run=args.dry_run)

if __name__ == "__main__":
    main()
