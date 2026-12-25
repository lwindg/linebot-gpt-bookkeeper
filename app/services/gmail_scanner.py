# -*- coding: utf-8 -*-
"""Gmail missing-expense scanner (0-token pre-filter + gemini-3.5-flash-lite + SQLite dedupe).

Scans recent bank alerts, online receipts, and e-invoices via `gws gmail`,
compares them against local SQLite ledger (synced from Notion), and stores
only truly unlogged candidates for 1-tap confirmation in Telegram.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from pypdf import PdfReader

from app.assistant_cli import (
    _ASSISTANT_LAST_CREATED_KEY,
    _best_effort_sync_local_cache,
    _build_entries_for_ingest,
)
from app.services.automation_settings import list_recurring_rules, match_recurring_rule
from app.services.fast_bookkeeper import _load_allowed_categories, load_gemini_api_key
from app.services.kv_store import KVStore
from app.services.local_ledger import LocalLedger
from app.services.webhook_sender import send_multiple_webhooks, send_to_webhook
from app.shared.category_resolver import resolve_category_input
from app.shared.necessity_resolver import is_allowed_necessity
from app.shared.payment_resolver import _get_canonical_methods, normalize_payment_method
from app.shared.private_config import CREDENTIALS_HOME, default_projects, prompt_hints
from app.shared.project_resolver import resolve_best_project, sort_projects_for_display

logger = logging.getLogger(__name__)

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
DEFAULT_GMAIL_MODEL = "gemini-3.5-flash-lite"
FALLBACK_GMAIL_MODEL = "gemini-2.5-flash-lite"

# Ensure gws (node-based CLI) works even under launchd non-interactive PATH
_EXTRA_PATHS = [
    str(CREDENTIALS_HOME / "runtime" / "node-v24.22.3-darwin-arm64" / "bin"),
    "/opt/homebrew/bin",
    "/usr/local/bin",
]

DEFAULT_GMAIL_QUERY_TEMPLATE = (
    "newer_than:{days}d ("
    "from:sinopac.com OR from:tcb-bank.com.tw OR from:taishinbank.com.tw OR "
    "from:hncb.com.tw OR from:ubot.com.tw OR from:fubon.com OR from:dbs.com OR "
    "from:eticket@thsrc.com.tw OR from:uber.com OR from:anthropic.com OR "
    "from:openai.com OR from:googleplay-noreply@google.com OR "
    "from:payments-noreply@google.com OR from:apple.com OR from:shopee.tw OR "
    "subject:消費通知 OR subject:轉帳對帳單 OR subject:電子發票開立 OR subject:付款成功"
    ")"
)

_SKIP_SUBJECT_PATTERNS = (
    "成功登入通知",
    "登入成功通知",
    "登入錯誤通知",
    "快速登入",
    "密碼變更",
    "一次性密碼",
    "動態密碼",
    "驗證碼",
    "繳費提醒",
    "點數兌換",
    "卡友",
    "消費月報",
    "消費分析",
    "電子綜合對帳單",
    "證券電子月對帳單",
    "活動通知",
    "優惠通知",
    "促銷",
    "轉運服務",
)

_SKIP_BODY_MARKERS = (
    "PDF加密信件",
    "請您開啟附檔時：輸入預設密碼",
)

_EXPLICIT_AMOUNT_RE = re.compile(
    r"(?:NT\$|\$|USD|JPY|EUR|台幣|(?:消費|交易|發票總?|應付|實付)?金額[：:\s]*[0-9,]+|總計[：:\s]*[0-9,]+)"
)
_INVOICE_PDF_NAME_HINTS = ("發票", "invoice", "receipt", "收據", "明細")
_STATEMENT_PDF_EXCLUDE_HINTS = ("對帳單", "statement", "paymentslip", "繳款聯", "月結")


def _parse_gmail_message_time(msg: dict[str, Any] | None, header_date: str = "") -> str:
    """Return Asia/Taipei ISO-8601 timestamp from Gmail internalDate or Date header."""
    if isinstance(msg, dict) and msg.get("internalDate"):
        try:
            ms = int(str(msg["internalDate"]).strip())
            return datetime.fromtimestamp(ms / 1000.0, tz=TAIPEI_TZ).isoformat()
        except Exception:
            pass
    if header_date:
        try:
            dt = parsedate_to_datetime(header_date)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TAIPEI_TZ)
            return dt.astimezone(TAIPEI_TZ).isoformat()
        except Exception:
            pass
    return ""


def _find_small_pdf_attachments(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Find non-statement PDF attachments suitable for unencrypted e-invoice text extraction."""
    found: list[dict[str, Any]] = []

    def walk(part: dict[str, Any]) -> None:
        filename = str(part.get("filename") or "").strip()
        mime = str(part.get("mimeType") or "").lower()
        body = part.get("body") or {}
        att_id = str(body.get("attachmentId") or "").strip()
        size = int(body.get("size") or 0)
        fname_l = filename.lower()
        if (
            filename
            and att_id
            and (fname_l.endswith(".pdf") or mime == "application/pdf")
            and (size <= 0 or size <= 2_500_000)
            and not any(bad in fname_l for bad in _STATEMENT_PDF_EXCLUDE_HINTS)
        ):
            found.append(
                {
                    "filename": filename,
                    "attachment_id": att_id,
                    "size": size,
                }
            )
        for sub in part.get("parts") or []:
            if isinstance(sub, dict):
                walk(sub)

    walk(payload or {})
    return found


def extract_unencrypted_pdf_attachment_text(
    message_id: str,
    payload: dict[str, Any] | None,
    *,
    body_text: str = "",
) -> str:
    """Extract text from unencrypted e-invoice/receipt PDF attachments (e.g., TradeVan).

    Encrypted PDFs are silently skipped without touching any password store.
    """
    pdfs = _find_small_pdf_attachments(payload)
    if not pdfs:
        return ""

    body_has_amount = bool(_EXPLICIT_AMOUNT_RE.search(body_text or ""))
    chunks: list[str] = []
    for att in pdfs[:2]:
        fname = att["filename"]
        fname_l = fname.lower()
        is_invoice_like = any(h in fname_l for h in _INVOICE_PDF_NAME_HINTS)
        if body_has_amount and not is_invoice_like:
            continue
        try:
            res = _gws_json(
                [
                    "gmail",
                    "users",
                    "messages",
                    "attachments",
                    "get",
                    "--params",
                    json.dumps({"userId": "me", "messageId": message_id, "id": att["attachment_id"]}),
                ],
                timeout=20,
            )
            data = str(res.get("data") or "")
            if not data:
                continue
            raw = base64.urlsafe_b64decode(data + "==")
            reader = PdfReader(io.BytesIO(raw))
            if reader.is_encrypted:
                continue
            pages: list[str] = []
            for page in reader.pages[:3]:
                txt = (page.extract_text() or "").strip()
                if txt:
                    pages.append(txt)
            joined = re.sub(r"\s+", " ", "\n".join(pages)).strip()
            if joined:
                chunks.append(f"[附件 PDF：{fname}]\n{joined[:1600]}")
        except Exception as exc:
            logger.debug("Skipping PDF attachment %s for %s: %s", fname, message_id, exc)
            continue
    return "\n".join(chunks)


def _gws_env() -> dict[str, str]:
    env = dict(os.environ)
    cur = env.get("PATH", "")
    parts = [p for p in _EXTRA_PATHS if p not in cur.split(":")]
    env["PATH"] = ":".join(parts + ([cur] if cur else []))
    return env


def _gws_json(args: list[str], *, timeout: int = 30) -> dict[str, Any]:
    res = subprocess.run(["gws", *args], capture_output=True, text=True, timeout=timeout, env=_gws_env())
    if res.returncode != 0:
        raise RuntimeError(f"gws failed: {(res.stderr or res.stdout).strip()[:300]}")
    return json.loads(res.stdout)


def extract_email_plain_text(payload: dict[str, Any] | None) -> str:
    """Recursively extract readable text from a Gmail message payload."""
    chunks: list[tuple[str, str]] = []

    def walk(part: dict[str, Any]) -> None:
        mime = str(part.get("mimeType") or "").lower()
        body_data = (part.get("body") or {}).get("data")
        if body_data and mime in ("text/plain", "text/html"):
            try:
                raw = base64.urlsafe_b64decode(body_data + "==").decode("utf-8", errors="ignore")
            except Exception:
                raw = ""
            if mime == "text/html":
                raw = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
                raw = re.sub(r"<[^>]+>", " ", raw)
                raw = unescape(raw)
            cleaned = re.sub(r"\s+", " ", raw).strip()
            if cleaned:
                chunks.append((mime, cleaned))
        for sub in part.get("parts") or []:
            if isinstance(sub, dict):
                walk(sub)

    walk(payload or {})
    plains = [t for m, t in chunks if m == "text/plain" and len(t) > 15]
    if plains:
        return "\n".join(plains)
    return "\n".join(t for _, t in chunks)


def should_skip_email(subject: str, body: str) -> str | None:
    """Return skip reason if email is definitely noise or encrypted-PDF-only."""
    subj = (subject or "").strip()
    for pat in _SKIP_SUBJECT_PATTERNS:
        if pat in subj:
            return f"skip_subject:{pat}"
    if any(m in (body or "") for m in _SKIP_BODY_MARKERS):
        # If there is no explicit dollar amount in body text, it's encrypted-PDF-only.
        if not re.search(r"(?:NT\$|\$|USD|JPY|台幣|金額[：:]\s*[0-9,]+)", body or ""):
            return "skip_encrypted_pdf"
    if len((body or "").strip()) < 20:
        return "skip_empty_body"
    return None


class GmailExpenseScanner:
    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        api_key: str | None = None,
        model: str | None = None,
    ):
        self.ledger = LocalLedger(db_path)
        self._api_key = api_key
        self.model = (model or os.getenv("FAST_BK_GMAIL_MODEL", "") or DEFAULT_GMAIL_MODEL).strip()
        self.fallback_model = (os.getenv("FAST_BK_GMAIL_FALLBACK", "") or FALLBACK_GMAIL_MODEL).strip()
        self._init_tables()

    @property
    def api_key(self) -> str:
        if not self._api_key:
            self._api_key = load_gemini_api_key()
        return self._api_key

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.ledger.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_tables(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS gmail_seen (
                    message_id TEXT PRIMARY KEY,
                    status TEXT,
                    subject TEXT,
                    sender TEXT,
                    email_date TEXT,
                    scanned_at TEXT
                );
                CREATE TABLE IF NOT EXISTS gmail_scan_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT,
                    finished_at TEXT,
                    trigger_source TEXT DEFAULT 'cli',
                    days INTEGER,
                    window_start TEXT,
                    window_end TEXT,
                    total_listed INTEGER DEFAULT 0,
                    checked INTEGER DEFAULT 0,
                    skipped_seen INTEGER DEFAULT 0,
                    skipped_noise INTEGER DEFAULT 0,
                    matched_existing INTEGER DEFAULT 0,
                    deduped INTEGER DEFAULT 0,
                    new_candidates_count INTEGER DEFAULT 0,
                    latest_email_at TEXT,
                    latest_email_subject TEXT,
                    oldest_email_at TEXT,
                    rescan_seen INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'ok'
                );
                CREATE INDEX IF NOT EXISTS idx_gsr_finished ON gmail_scan_runs(finished_at);
                CREATE TABLE IF NOT EXISTS gmail_candidates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id TEXT,
                    status TEXT DEFAULT 'pending',
                    date TEXT,
                    time TEXT,
                    item TEXT,
                    currency TEXT DEFAULT 'TWD',
                    original_amount REAL,
                    twd_estimate REAL,
                    payment_method TEXT,
                    category TEXT,
                    necessity TEXT,
                    project TEXT DEFAULT '日常',
                    tx_type TEXT DEFAULT '支出',
                    detail TEXT,
                    sender TEXT,
                    subject TEXT,
                    rule_id TEXT,
                    rule_mode TEXT,
                    target_account TEXT,
                    source_kind TEXT DEFAULT 'email',
                    entries_json TEXT,
                    created_at TEXT,
                    resolved_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_gc_status ON gmail_candidates(status);
                CREATE INDEX IF NOT EXISTS idx_gc_msgid ON gmail_candidates(message_id);
                CREATE TABLE IF NOT EXISTS recurring_reminders_sent (
                    rule_id TEXT NOT NULL,
                    year_month TEXT NOT NULL,
                    sent_at TEXT,
                    PRIMARY KEY (rule_id, year_month)
                );
                """
            )
            existing_seen_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(gmail_seen)").fetchall()
            }
            if "email_date" not in existing_seen_cols:
                conn.execute("ALTER TABLE gmail_seen ADD COLUMN email_date TEXT")

            existing_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(gmail_candidates)").fetchall()
            }
            for col_name, col_def in (
                ("rule_id", "TEXT"),
                ("rule_mode", "TEXT"),
                ("target_account", "TEXT"),
                ("source_kind", "TEXT DEFAULT 'email'"),
                ("entries_json", "TEXT"),
            ):
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE gmail_candidates ADD COLUMN {col_name} {col_def}")

    def _is_seen(self, message_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM gmail_seen WHERE message_id = ?", (message_id,)).fetchone()
            return row is not None

    def _mark_seen(
        self,
        message_id: str,
        status: str,
        subject: str,
        sender: str,
        *,
        email_date: str = "",
    ) -> None:
        now_iso = datetime.now(TAIPEI_TZ).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO gmail_seen (message_id, status, subject, sender, email_date, scanned_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_id) DO UPDATE SET
                    status = excluded.status,
                    email_date = COALESCE(NULLIF(excluded.email_date, ''), gmail_seen.email_date),
                    scanned_at = excluded.scanned_at
                """,
                (message_id, status, subject[:200], sender[:150], email_date, now_iso),
            )

    def _record_scan_run(self, run_info: dict[str, Any]) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO gmail_scan_runs (
                    started_at, finished_at, trigger_source, days, window_start, window_end,
                    total_listed, checked, skipped_seen, skipped_noise, matched_existing,
                    deduped, new_candidates_count, latest_email_at, latest_email_subject,
                    oldest_email_at, rescan_seen, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_info.get("started_at") or "",
                    run_info.get("finished_at") or "",
                    run_info.get("trigger_source") or "cli",
                    int(run_info.get("days") or 0),
                    run_info.get("window_start") or "",
                    run_info.get("window_end") or "",
                    int(run_info.get("total_listed") or 0),
                    int(run_info.get("checked") or 0),
                    int(run_info.get("skipped_seen") or 0),
                    int(run_info.get("skipped_noise") or 0),
                    int(run_info.get("matched_existing") or 0),
                    int(run_info.get("deduped") or 0),
                    int(run_info.get("new_candidates_count") or 0),
                    run_info.get("latest_email_at") or "",
                    str(run_info.get("latest_email_subject") or "")[:200],
                    run_info.get("oldest_email_at") or "",
                    1 if run_info.get("rescan_seen") else 0,
                    run_info.get("status") or "ok",
                ),
            )
            return int(cur.lastrowid)

    def get_scan_status(self, *, recent_limit: int = 5) -> dict[str, Any]:
        """Return latest Gmail consumption scan run, covered timestamps, and statement list metadata."""
        with self._connect() as conn:
            run_rows = conn.execute(
                """
                SELECT * FROM gmail_scan_runs
                ORDER BY id DESC
                LIMIT ?
                """,
                (max(1, int(recent_limit)),),
            ).fetchall()
            recent_runs = [dict(r) for r in run_rows]

            seen_stats = conn.execute(
                "SELECT COUNT(*) AS cnt, MAX(scanned_at) AS max_scanned, MAX(email_date) AS max_email_date FROM gmail_seen"
            ).fetchone()
            latest_seen_row = conn.execute(
                """
                SELECT message_id, status, subject, sender, email_date, scanned_at
                FROM gmail_seen
                ORDER BY COALESCE(NULLIF(email_date, ''), scanned_at) DESC, scanned_at DESC
                LIMIT 1
                """
            ).fetchone()

            meta_rows = {}
            try:
                for mr in conn.execute("SELECT key, value FROM sync_meta").fetchall():
                    meta_rows[str(mr["key"])] = str(mr["value"] or "")
            except sqlite3.OperationalError:
                pass

        last_run = recent_runs[0] if recent_runs else None
        if last_run is None and seen_stats and seen_stats["max_scanned"]:
            last_run = {
                "id": None,
                "started_at": seen_stats["max_scanned"],
                "finished_at": seen_stats["max_scanned"],
                "trigger_source": "schedule",
                "days": 3,
                "window_start": "",
                "window_end": seen_stats["max_scanned"],
                "total_listed": 0,
                "checked": 0,
                "skipped_seen": 0,
                "skipped_noise": 0,
                "matched_existing": 0,
                "deduped": 0,
                "new_candidates_count": 0,
                "latest_email_at": (latest_seen_row["email_date"] or "") if latest_seen_row else "",
                "latest_email_subject": (latest_seen_row["subject"] or "") if latest_seen_row else "",
                "oldest_email_at": "",
                "rescan_seen": 0,
                "status": "ok",
                "inferred_from_seen": True,
            }

        statement_meta = {
            "last_checked_at": meta_rows.get("last_statement_list_at") or "",
            "last_days": int(meta_rows["last_statement_list_days"]) if meta_rows.get("last_statement_list_days", "").isdigit() else None,
            "latest_email_at": meta_rows.get("last_statement_latest_email_at") or "",
            "last_count": int(meta_rows["last_statement_list_count"]) if meta_rows.get("last_statement_list_count", "").isdigit() else None,
        }

        return {
            "last_run": last_run,
            "recent_runs": recent_runs,
            "seen_total": int(seen_stats["cnt"] or 0) if seen_stats else 0,
            "last_seen_scanned_at": (seen_stats["max_scanned"] or "") if seen_stats else "",
            "last_ledger_sync_at": meta_rows.get("last_sync_at") or "",
            "statement_list": statement_meta,
        }

    def _is_already_in_ledger(
        self,
        *,
        date_str: str,
        currency: str,
        original_amount: float,
        twd_estimate: float,
    ) -> bool:
        """Check if a matching transaction already exists in SQLite within +/- 3 days."""
        if not date_str:
            return False
        try:
            d = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
        except ValueError:
            return False
        d_min = (d - timedelta(days=3)).strftime("%Y-%m-%d")
        d_max = (d + timedelta(days=3)).strftime("%Y-%m-%d")

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT currency, original_amount, twd_amount
                FROM transactions
                WHERE archived = 0 AND date >= ? AND date <= ?
                """,
                (d_min, d_max),
            ).fetchall()

        target_orig = abs(float(original_amount or 0))
        target_twd = abs(float(twd_estimate or 0))
        cur = (currency or "TWD").upper()

        for r in rows:
            r_cur = str(r["currency"] or "TWD").upper()
            r_orig = abs(float(r["original_amount"] or 0))
            r_twd = abs(float(r["twd_amount"] or 0))

            if r_cur == cur and target_orig > 0 and abs(r_orig - target_orig) <= 1.0:
                return True
            if target_twd > 0 and r_twd > 0:
                tol = max(15.0, target_twd * 0.05) if cur != "TWD" else 2.0
                if abs(r_twd - target_twd) <= tol:
                    return True
        return False

    def _has_similar_pending_candidate(
        self,
        *,
        date_str: str,
        currency: str,
        original_amount: float,
        twd_estimate: float,
    ) -> bool:
        """Prevent duplicate candidates when both bank alert AND merchant receipt arrive."""
        if not date_str:
            return False
        try:
            d = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
        except ValueError:
            return False
        d_min = (d - timedelta(days=2)).strftime("%Y-%m-%d")
        d_max = (d + timedelta(days=2)).strftime("%Y-%m-%d")
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT currency, original_amount, twd_estimate
                FROM gmail_candidates
                WHERE status IN ('pending', 'booked', 'ignored') AND date >= ? AND date <= ?
                """,
                (d_min, d_max),
            ).fetchall()

        target_orig = abs(float(original_amount or 0))
        target_twd = abs(float(twd_estimate or 0))
        cur = (currency or "TWD").upper()
        for r in rows:
            r_cur = str(r["currency"] or "TWD").upper()
            r_orig = abs(float(r["original_amount"] or 0))
            r_twd = abs(float(r["twd_estimate"] or 0))
            if r_cur == cur and target_orig > 0 and abs(r_orig - target_orig) <= 1.0:
                return True
            if target_twd > 0 and r_twd > 0:
                tol = max(15.0, target_twd * 0.05) if cur != "TWD" else 2.0
                if abs(r_twd - target_twd) <= tol:
                    return True
        return False

    def _call_gemini_json(self, *, sys_prompt: str, user_text: str) -> dict[str, Any]:
        models = [self.model]
        if self.fallback_model and self.fallback_model != self.model:
            models.append(self.fallback_model)

        last_err: Exception | None = None
        for m in models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
            payload = {
                "systemInstruction": {"parts": [{"text": sys_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_text}]}],
                "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json"},
            }
            try:
                resp = requests.post(url, params={"key": self.api_key}, json=payload, timeout=30)
                if resp.status_code in (404, 429, 500, 503) and m != models[-1]:
                    last_err = RuntimeError(f"Gemini {m} HTTP {resp.status_code}")
                    continue
                if resp.status_code != 200:
                    raise RuntimeError(f"Gemini {m} HTTP {resp.status_code}: {resp.text[:200]}")
                cands = resp.json().get("candidates") or []
                parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
                raw = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
                if raw.startswith("```"):
                    raw = raw.strip("`")
                    if raw.lower().startswith("json"):
                        raw = raw[4:].strip()
                data = json.loads(raw)
                return data if isinstance(data, dict) else {}
            except Exception as exc:
                last_err = exc
                if m != models[-1]:
                    continue
                raise
        raise last_err or RuntimeError("Gemini JSON request failed")

    def _extract_with_gemini(self, *, sender: str, subject: str, email_date: str, body: str) -> dict[str, Any]:
        cats = "、".join(_load_allowed_categories())
        pays = "、".join(m for m in _get_canonical_methods() if m != "N/A")
        sys_prompt = f"""你是記帳郵件解析器。請判斷這封信是否代表一筆「實際已發生的消費／扣款／轉帳支出收據」，若不是（例如廣告、登入通知、繳費提醒、月報、出貨通知無金額、僅含加密PDF附件無明細），回傳 {{"is_transaction": false, "entries": []}}。

若為真實交易，請回傳單一 JSON（無 markdown 圍欄）：
{{
  "is_transaction": true,
  "entries": [
    {{
      "日期": "YYYY-MM-DD（注意民國年 115 = 2026）",
      "時間": "HH:MM 或 null",
      "品項": "簡潔商家或品項名稱（例如 OpenAI ChatGPT 訂閱、高鐵票、合庫轉帳 700 郵局）",
      "原幣別": "TWD / USD / JPY / EUR",
      "原幣金額": 正數金額,
      "預估台幣": 約當台幣金額（若原幣為 TWD 則與原幣金額相同）,
      "付款方式": "依寄件人與卡別判斷，只能從允許清單選，不確定填 N/A",
      "分類": "只能從允許分類選",
      "必要性": "必要日常支出 / 想吃想買但合理 / 療癒性支出 / 衝動購物（提醒）",
      "明細說明": "精簡備註（如訂單號或轉入行庫）"
    }}
  ]
}}

銀行與分類提示：
- 永豐銀行信用卡（末四碼 8006 等）→ 大戶信用卡
- 合作金庫 / TCB-BANK → 合庫；若是轉帳給其他銀行（如 812 台新、807 永豐），分類選 `系統/轉帳`
- AI 訂閱／API（OpenAI、ChatGPT、Anthropic、Claude、OpenRouter、Google Cloud）→ `系統/虛擬服務`
- 台新狗卡 / gogo → 台新狗卡
- 富邦 Costco → 富邦 Costco
- 蝦皮電子發票／賣場通知若未明確註明以「蝦皮錢包／蝦皮餘額」付款，付款方式填 N/A（勿僅因寄件人為蝦皮就預設填 蝦皮）

允許付款方式：{pays}
允許分類：{cats}
"""
        user_text = f"寄件人：{sender}\n日期：{email_date}\n主旨：{subject}\n內文：\n{body[:3600]}"
        data = self._call_gemini_json(sys_prompt=sys_prompt, user_text=user_text)
        return data if isinstance(data, dict) and data else {"is_transaction": False, "entries": []}

    def _lookup_seen_meta(self, message_id: str) -> dict[str, str]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT subject, sender, email_date, scanned_at FROM gmail_seen WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if not row:
                return {}
            return {
                "subject": str(row["subject"] or ""),
                "sender": str(row["sender"] or ""),
                "email_date": str(row["email_date"] or ""),
                "scanned_at": str(row["scanned_at"] or ""),
            }

    def scan(
        self,
        *,
        days: int = 3,
        max_messages: int = 35,
        dry_run: bool = False,
        rescan_seen: bool = False,
        sync_ledger: bool = True,
        trigger_source: str = "cli",
    ) -> dict[str, Any]:
        """Scan recent Gmail messages and return newly detected missing expenses."""
        started_dt = datetime.now(TAIPEI_TZ)
        started_iso = started_dt.isoformat()
        days_int = max(1, int(days))
        window_start_iso = (started_dt - timedelta(days=days_int)).isoformat()
        previous_run = self.get_scan_status(recent_limit=1).get("last_run")

        if sync_ledger:
            try:
                self.ledger.sync_from_notion(full=False)
            except Exception as exc:
                logger.warning("Notion sync before Gmail scan failed: %s", exc)

        q = DEFAULT_GMAIL_QUERY_TEMPLATE.format(days=days_int)
        listing = _gws_json(
            ["gmail", "users", "messages", "list", "--params", json.dumps({"userId": "me", "q": q, "maxResults": max_messages})]
        )
        msgs = listing.get("messages") or []
        all_msg_ids = [str(m["id"]) for m in msgs if isinstance(m, dict) and m.get("id")]
        total_listed = len(all_msg_ids)

        if not rescan_seen:
            msg_ids = [mid for mid in all_msg_ids if not self._is_seen(mid)]
        else:
            msg_ids = list(all_msg_ids)
        skipped_seen = total_listed - len(msg_ids)

        latest_email_at = ""
        latest_email_subject = ""
        oldest_email_at = ""

        def _update_email_bounds(email_iso: str, subj: str) -> None:
            nonlocal latest_email_at, latest_email_subject, oldest_email_at
            if not email_iso:
                return
            if not latest_email_at or email_iso > latest_email_at:
                latest_email_at = email_iso
                latest_email_subject = subj
            if not oldest_email_at or email_iso < oldest_email_at:
                oldest_email_at = email_iso

        if not msg_ids:
            # Best-effort: inspect the newest listed email so we know the exact coverage timestamp
            if all_msg_ids:
                newest_mid = all_msg_ids[0]
                cached = self._lookup_seen_meta(newest_mid)
                if cached.get("email_date"):
                    _update_email_bounds(cached["email_date"], cached.get("subject", ""))
                else:
                    try:
                        meta = _gws_json(
                            ["gmail", "users", "messages", "get", "--params", json.dumps({"userId": "me", "id": newest_mid, "format": "metadata"})],
                            timeout=15,
                        )
                        hdrs = {str(h.get("name", "")).lower(): str(h.get("value", "")) for h in ((meta.get("payload") or {}).get("headers") or [])}
                        iso_t = _parse_gmail_message_time(meta, hdrs.get("date", ""))
                        subj_t = hdrs.get("subject", "") or cached.get("subject", "")
                        if iso_t:
                            _update_email_bounds(iso_t, subj_t)
                            if not dry_run and cached:
                                with self._connect() as conn:
                                    conn.execute(
                                        "UPDATE gmail_seen SET email_date = ? WHERE message_id = ? AND (email_date IS NULL OR email_date = '')",
                                        (iso_t, newest_mid),
                                    )
                    except Exception:
                        if previous_run and previous_run.get("latest_email_at"):
                            latest_email_at = str(previous_run.get("latest_email_at") or "")
                            latest_email_subject = str(previous_run.get("latest_email_subject") or "")

            finished_iso = datetime.now(TAIPEI_TZ).isoformat()
            current_run = {
                "started_at": started_iso,
                "finished_at": finished_iso,
                "trigger_source": trigger_source,
                "days": days_int,
                "window_start": window_start_iso,
                "window_end": finished_iso,
                "total_listed": total_listed,
                "checked": 0,
                "skipped_seen": skipped_seen,
                "skipped_noise": 0,
                "matched_existing": 0,
                "deduped": 0,
                "new_candidates_count": 0,
                "latest_email_at": latest_email_at,
                "latest_email_subject": latest_email_subject,
                "oldest_email_at": oldest_email_at,
                "rescan_seen": 1 if rescan_seen else 0,
                "status": "ok",
            }
            if not dry_run:
                current_run["id"] = self._record_scan_run(current_run)

            return {
                "status": "ok",
                "days": days_int,
                "total_listed": total_listed,
                "skipped_seen": skipped_seen,
                "checked": 0,
                "skipped_noise": 0,
                "matched_existing": 0,
                "deduped": 0,
                "new_candidates": [],
                "pending_candidates": self.list_pending_candidates(),
                "previous_run": previous_run,
                "current_run": current_run,
                "latest_email_at": latest_email_at,
                "latest_email_subject": latest_email_subject,
                "window_start": window_start_iso,
                "window_end": finished_iso,
                "scan_status": self.get_scan_status(),
            }

        def _fetch_full(mid: str) -> dict[str, Any] | None:
            try:
                return _gws_json(
                    ["gmail", "users", "messages", "get", "--params", json.dumps({"userId": "me", "id": mid, "format": "full"})]
                )
            except Exception as exc:
                logger.warning("Failed fetching gmail %s: %s", mid, exc)
                return None

        with ThreadPoolExecutor(max_workers=6) as ex:
            full_msgs = list(ex.map(_fetch_full, msg_ids))

        skipped_noise = 0
        matched_existing = 0
        deduped = 0
        llm_calls = 0
        new_candidates: list[dict[str, Any]] = []
        seen_batch_keys: list[tuple[str, str, float, float]] = []

        for mid, msg in zip(msg_ids, full_msgs):
            if not msg:
                continue
            payload = msg.get("payload") or {}
            hdrs = {str(h.get("name", "")).lower(): str(h.get("value", "")) for h in (payload.get("headers") or [])}
            sender = hdrs.get("from", "")
            subject = hdrs.get("subject", "")
            email_date = hdrs.get("date", "")
            email_iso = _parse_gmail_message_time(msg, email_date)
            _update_email_bounds(email_iso, subject)
            body = extract_email_plain_text(payload)

            skip_reason = should_skip_email(subject, body)
            if skip_reason:
                skipped_noise += 1
                if not dry_run:
                    self._mark_seen(mid, skip_reason, subject, sender, email_date=email_iso)
                continue

            pdf_text = extract_unencrypted_pdf_attachment_text(mid, payload, body_text=body)
            if pdf_text:
                body = f"{body}\n\n{pdf_text}"

            llm_calls += 1
            try:
                extracted = self._extract_with_gemini(sender=sender, subject=subject, email_date=email_date, body=body)
            except Exception as exc:
                logger.warning("Gemini extraction failed for %s: %s", mid, exc)
                continue

            entries = extracted.get("entries") or []
            if not extracted.get("is_transaction") or not isinstance(entries, list) or not entries:
                skipped_noise += 1
                if not dry_run:
                    self._mark_seen(mid, "non_transaction", subject, sender, email_date=email_iso)
                continue

            msg_had_new = False
            for e in entries:
                if not isinstance(e, dict):
                    continue
                date_str = str(e.get("日期") or "").strip()[:10]
                item = str(e.get("品項") or "").strip()
                try:
                    orig_amt = abs(float(e.get("原幣金額") or 0))
                except Exception:
                    orig_amt = 0.0
                if not item or orig_amt <= 0:
                    continue
                cur = str(e.get("原幣別") or "TWD").strip().upper() or "TWD"
                try:
                    twd_est = abs(float(e.get("預估台幣") or (orig_amt if cur == "TWD" else 0)))
                except Exception:
                    twd_est = orig_amt if cur == "TWD" else 0.0

                if self._is_already_in_ledger(
                    date_str=date_str,
                    currency=cur,
                    original_amount=orig_amt,
                    twd_estimate=twd_est,
                ):
                    matched_existing += 1
                    continue

                # Cross-email dedupe (same scan batch or already pending)
                if self._has_similar_pending_candidate(
                    date_str=date_str,
                    currency=cur,
                    original_amount=orig_amt,
                    twd_estimate=twd_est,
                ) or any(
                    sc == cur and abs(so - orig_amt) <= 1.0 and abs((datetime.strptime(sd, "%Y-%m-%d") - datetime.strptime(date_str, "%Y-%m-%d")).days) <= 2
                    for sd, sc, so, _st in seen_batch_keys
                    if sd and date_str
                ):
                    deduped += 1
                    continue

                seen_batch_keys.append((date_str, cur, orig_amt, twd_est))
                cat_str = str(e.get("分類") or "家庭/雜項").strip()
                pay_str = str(e.get("付款方式") or "N/A").strip() or "N/A"
                detail_str = str(e.get("明細說明") or "").strip()
                searchable = f"{subject}\n{body}\n{item}\n{detail_str}"
                matched_rule = match_recurring_rule(
                    payment_method=pay_str,
                    searchable_text=searchable,
                    amount=orig_amt,
                )

                rule_id = ""
                rule_mode = ""
                target_account = ""
                project_str = "日常"

                if matched_rule:
                    rule_id = str(matched_rule.get("id") or "")
                    rule_mode = str(matched_rule.get("mode") or "")
                    pay_str = str(matched_rule.get("source_account") or pay_str)
                    project_str = str(matched_rule.get("project") or "日常")
                    if rule_mode == "self_transfer":
                        target_account = str(matched_rule.get("target_account") or "")
                        item = f"{pay_str} → {target_account}"
                        cat_str = "系統/轉帳"
                        necessity_str = "N/A"
                        tx_type_str = "轉帳"
                        if matched_rule.get("note") and not detail_str:
                            detail_str = str(matched_rule["note"])
                    else:
                        item = str(matched_rule.get("name") or item)
                        cat_str = str(matched_rule.get("category") or cat_str)
                        necessity_str = str(matched_rule.get("necessity") or "必要日常支出")
                        tx_type_str = "支出"
                else:
                    is_transfer = cat_str in ("系統/轉帳", "系統/提款", "系統/換匯", "系統/繳卡費")
                    necessity_str = "N/A" if is_transfer else str(e.get("必要性") or "必要日常支出").strip()
                    tx_type_str = "轉帳" if is_transfer else "支出"

                cand = {
                    "message_id": mid,
                    "date": date_str or datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d"),
                    "time": str(e.get("時間") or "").strip() or None,
                    "item": item,
                    "currency": cur,
                    "original_amount": orig_amt,
                    "twd_estimate": twd_est or orig_amt,
                    "payment_method": pay_str,
                    "category": cat_str,
                    "necessity": necessity_str,
                    "project": project_str,
                    "tx_type": tx_type_str,
                    "detail": detail_str,
                    "sender": sender[:150],
                    "subject": subject[:200],
                    "rule_id": rule_id,
                    "rule_mode": rule_mode,
                    "target_account": target_account,
                    "source_kind": "email",
                }
                if not dry_run:
                    cand["id"] = self._insert_candidate(cand)
                new_candidates.append(cand)
                msg_had_new = True

            if not dry_run:
                self._mark_seen(mid, "candidate" if msg_had_new else "matched", subject, sender, email_date=email_iso)

        # Also preserve previous latest_email_at if newer than current batch (e.g. if newest was already seen)
        if all_msg_ids and all_msg_ids[0] not in msg_ids:
            cached = self._lookup_seen_meta(all_msg_ids[0])
            if cached.get("email_date"):
                _update_email_bounds(cached["email_date"], cached.get("subject", ""))

        finished_iso = datetime.now(TAIPEI_TZ).isoformat()
        current_run = {
            "started_at": started_iso,
            "finished_at": finished_iso,
            "trigger_source": trigger_source,
            "days": days_int,
            "window_start": window_start_iso,
            "window_end": finished_iso,
            "total_listed": total_listed,
            "checked": len(msg_ids),
            "skipped_seen": skipped_seen,
            "skipped_noise": skipped_noise,
            "matched_existing": matched_existing,
            "deduped": deduped,
            "new_candidates_count": len(new_candidates),
            "latest_email_at": latest_email_at,
            "latest_email_subject": latest_email_subject,
            "oldest_email_at": oldest_email_at,
            "rescan_seen": 1 if rescan_seen else 0,
            "status": "ok",
        }
        if not dry_run:
            current_run["id"] = self._record_scan_run(current_run)

        return {
            "status": "ok",
            "model": self.model,
            "days": days_int,
            "total_listed": total_listed,
            "skipped_seen": skipped_seen,
            "checked": len(msg_ids),
            "llm_calls": llm_calls,
            "skipped_noise": skipped_noise,
            "matched_existing": matched_existing,
            "deduped": deduped,
            "new_candidates": new_candidates,
            "pending_candidates": self.list_pending_candidates() if not dry_run else new_candidates,
            "previous_run": previous_run,
            "current_run": current_run,
            "latest_email_at": latest_email_at,
            "latest_email_subject": latest_email_subject,
            "window_start": window_start_iso,
            "window_end": finished_iso,
            "scan_status": self.get_scan_status(),
        }

    def _insert_candidate(self, cand: dict[str, Any]) -> int:
        now_iso = datetime.now(TAIPEI_TZ).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO gmail_candidates (
                    message_id, status, date, time, item, currency, original_amount,
                    twd_estimate, payment_method, category, necessity, project, tx_type,
                    detail, sender, subject, rule_id, rule_mode, target_account, source_kind, entries_json, created_at
                ) VALUES (?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cand["message_id"],
                    cand["date"],
                    cand["time"],
                    cand["item"],
                    cand["currency"],
                    cand["original_amount"],
                    cand["twd_estimate"],
                    cand["payment_method"],
                    cand["category"],
                    cand["necessity"],
                    cand["project"],
                    cand["tx_type"],
                    cand["detail"],
                    cand["sender"],
                    cand["subject"],
                    cand.get("rule_id") or "",
                    cand.get("rule_mode") or "",
                    cand.get("target_account") or "",
                    cand.get("source_kind") or "email",
                    cand.get("entries_json") or "",
                    now_iso,
                ),
            )
            return int(cur.lastrowid)

    def create_manual_candidate(self, cand: dict[str, Any]) -> int:
        """Public helper for statement PDF runners to enqueue unmatched items for 1-tap booking."""
        return self._insert_candidate(cand)

    def check_missing_recurring_rules(
        self,
        *,
        today: datetime | None = None,
        dry_run: bool = False,
        rules: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Return enabled recurring rules overdue this month that are missing from ledger & candidates."""
        now = today or datetime.now(TAIPEI_TZ)
        year_month = now.strftime("%Y-%m")
        day_of_month = now.day
        active_rules = [
            r for r in (rules if rules is not None else list_recurring_rules())
            if r.get("enabled", True) and r.get("remind_if_missing", True) and r.get("expected_day")
        ]

        missing: list[dict[str, Any]] = []
        with self._connect() as conn:
            month_txs = conn.execute(
                """
                SELECT date, item, payment_method, category, tx_type, original_amount, twd_amount, detail
                FROM transactions
                WHERE archived = 0 AND date LIKE ?
                """,
                (f"{year_month}-%",),
            ).fetchall()
            month_cands = conn.execute(
                """
                SELECT rule_id, payment_method, target_account, original_amount, item, status
                FROM gmail_candidates
                WHERE status IN ('pending', 'booked') AND date LIKE ?
                """,
                (f"{year_month}-%",),
            ).fetchall()

            for rule in active_rules:
                exp_day = int(rule["expected_day"])
                grace = int(rule.get("grace_days") or 2)
                if day_of_month < exp_day + grace:
                    continue

                rid = str(rule.get("id") or "")
                already_reminded = conn.execute(
                    "SELECT 1 FROM recurring_reminders_sent WHERE rule_id = ? AND year_month = ?",
                    (rid, year_month),
                ).fetchone()
                if already_reminded and not dry_run:
                    continue

                src = str(rule.get("source_account") or "").strip()
                tgt = str(rule.get("target_account") or "").strip()
                exp_amt = rule.get("expected_amount")
                mode = str(rule.get("mode") or "self_transfer")
                kws = [str(k).lower() for k in (rule.get("match_keywords") or []) if str(k).strip()]

                def _amt_matches(val: Any) -> bool:
                    if exp_amt is None:
                        return True
                    try:
                        ea = abs(float(exp_amt))
                        v = abs(float(val or 0))
                        return abs(v - ea) <= max(5.0, ea * 0.05)
                    except Exception:
                        return False

                found = False
                # 1) Check candidates (pending or booked)
                for c in month_cands:
                    if c["rule_id"] and str(c["rule_id"]) == rid:
                        found = True
                        break
                    if src and str(c["payment_method"] or "") == src and _amt_matches(c["original_amount"]):
                        if mode != "self_transfer" or not tgt or str(c["target_account"] or "") == tgt:
                            found = True
                            break

                # 2) Check local ledger transactions
                if not found:
                    for t in month_txs:
                        t_pay = str(t["payment_method"] or "")
                        t_text = f"{t['item'] or ''} {t['detail'] or ''}".lower()
                        if mode == "self_transfer":
                            if t_pay == tgt and str(t["tx_type"] or "") == "收入" and _amt_matches(t["twd_amount"] or t["original_amount"]):
                                found = True
                                break
                            if t_pay == src and str(t["category"] or "") == "系統/轉帳" and _amt_matches(t["twd_amount"] or t["original_amount"]):
                                if (tgt and tgt.lower() in t_text) or any(k in t_text for k in kws):
                                    found = True
                                    break
                        else:
                            if (not src or t_pay == src) and _amt_matches(t["twd_amount"] or t["original_amount"]):
                                if str(t["category"] or "") == str(rule.get("category") or "") or any(k in t_text for k in kws):
                                    found = True
                                    break

                if not found:
                    missing.append(
                        {
                            "rule_id": rid,
                            "name": rule.get("name"),
                            "mode": mode,
                            "source_account": src,
                            "target_account": tgt,
                            "expected_day": exp_day,
                            "expected_amount": exp_amt,
                            "year_month": year_month,
                            "note": rule.get("note") or "",
                        }
                    )
                    if not dry_run:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO recurring_reminders_sent (rule_id, year_month, sent_at)
                            VALUES (?, ?, ?)
                            """,
                            (rid, year_month, now.isoformat()),
                        )

        return missing

    def _apply_live_recurring_rule(self, cand: dict[str, Any]) -> dict[str, Any]:
        """Upgrade legacy pending candidates (scanned before a rule was added) against current rules."""
        if cand.get("status") != "pending" or cand.get("rule_mode") or cand.get("source_kind") == "invoice_csv":
            return cand
        searchable = f"{cand.get('subject') or ''}\n{cand.get('item') or ''}\n{cand.get('detail') or ''}"
        rule = match_recurring_rule(
            payment_method=str(cand.get("payment_method") or ""),
            searchable_text=searchable,
            amount=float(cand.get("original_amount") or 0),
        )
        if not rule:
            return cand
        updated = dict(cand)
        updated["rule_id"] = str(rule.get("id") or "")
        updated["rule_mode"] = str(rule.get("mode") or "")
        updated["payment_method"] = str(rule.get("source_account") or updated.get("payment_method") or "")
        updated["project"] = str(rule.get("project") or updated.get("project") or "日常")
        if updated["rule_mode"] == "self_transfer":
            updated["target_account"] = str(rule.get("target_account") or "")
            updated["item"] = f"{updated['payment_method']} → {updated['target_account']}"
            updated["category"] = "系統/轉帳"
            updated["necessity"] = "N/A"
            updated["tx_type"] = "轉帳"
        else:
            updated["item"] = str(rule.get("name") or updated.get("item") or "")
            updated["category"] = str(rule.get("category") or updated.get("category") or "")
            updated["necessity"] = str(rule.get("necessity") or "必要日常支出")
            updated["tx_type"] = "支出"
        return updated

    def list_pending_candidates(self, *, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM gmail_candidates
                WHERE status = 'pending'
                ORDER BY date DESC, id DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        return [self._apply_live_recurring_rule(dict(r)) for r in rows]

    def get_candidate(self, candidate_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM gmail_candidates WHERE id = ?", (int(candidate_id),)).fetchone()
            return self._apply_live_recurring_rule(dict(row)) if row else None

    def book_candidate(
        self,
        candidate_id: int,
        *,
        user_id: str,
        payment_method: str | None = None,
        book_mode: str | None = None,
        item: str | None = None,
        category: str | None = None,
        necessity: str | None = None,
        tx_type: str | None = None,
        project: str | None = None,
        detail: str | None = None,
    ) -> dict[str, Any]:
        cand = self.get_candidate(candidate_id)
        if not cand:
            return {"status": "error", "message": f"找不到候選紀錄 #{candidate_id}"}
        if cand["status"] != "pending":
            return {"status": "already_resolved", "message": f"ℹ️ #{candidate_id} 已處理過（狀態：{cand['status']}）"}

        chosen_payment = (payment_method or "").strip() or str(cand.get("payment_method") or "N/A").strip() or "N/A"
        chosen_item = (item or "").strip() or str(cand.get("item") or "").strip()
        chosen_cat = (category or "").strip() or str(cand.get("category") or "家庭/雜項").strip()
        chosen_project = (project or "").strip() or str(cand.get("project") or "日常").strip() or "日常"
        chosen_detail = (
            detail.strip()
            if isinstance(detail, str) and detail.strip()
            else (cand["detail"] or f"來自 Gmail：{cand['subject'][:60]}")
        )

        cat_overridden = bool((category or "").strip()) and chosen_cat != str(cand.get("category") or "").strip()
        if (tx_type or "").strip():
            chosen_tx_type = str(tx_type).strip()
        elif cat_overridden or not str(cand.get("tx_type") or "").strip():
            if chosen_cat == "系統/提款":
                chosen_tx_type = "提款"
            elif chosen_cat in ("系統/轉帳", "系統/換匯", "系統/繳卡費"):
                chosen_tx_type = "轉帳"
            elif chosen_cat.startswith("收入/"):
                chosen_tx_type = "收入"
            else:
                chosen_tx_type = "支出"
        else:
            chosen_tx_type = str(cand.get("tx_type") or "支出").strip() or "支出"

        if chosen_tx_type == "支出":
            req_nec = (necessity or "").strip()
            orig_nec = str(cand.get("necessity") or "").strip()
            if req_nec and req_nec != "N/A":
                chosen_necessity = req_nec
            elif orig_nec and orig_nec != "N/A":
                chosen_necessity = orig_nec
            else:
                chosen_necessity = "必要日常支出"
        else:
            chosen_necessity = "N/A"

        is_self_transfer = (
            str(cand.get("rule_mode") or "") == "self_transfer"
            and bool(str(cand.get("target_account") or "").strip())
        )
        is_multi_split = (
            str(cand.get("rule_mode") or "") == "multi_split"
            and bool(str(cand.get("entries_json") or "").strip())
        )
        if is_multi_split:
            try:
                parsed_ej = json.loads(str(cand["entries_json"]))
            except Exception as exc:
                return {"status": "error", "message": f"拆帳資料損毀：{exc}"}
            if isinstance(parsed_ej, dict) and isinstance(parsed_ej.get("modes"), dict):
                modes_map = parsed_ej["modes"]
                mode_key = (book_mode or "").strip() or str(parsed_ej.get("default_mode") or "per_item")
                split_rows = modes_map.get(mode_key) or modes_map.get("per_item") or next(iter(modes_map.values()), [])
            elif isinstance(parsed_ej, list):
                split_rows = parsed_ej
            else:
                return {"status": "error", "message": "拆帳資料格式不正確"}
            split_rows = [dict(r) for r in split_rows if isinstance(r, dict)]
            if payment_method and payment_method.strip():
                for row in split_rows:
                    row["付款方式"] = chosen_payment
            if project and project.strip():
                for row in split_rows:
                    row["專案"] = chosen_project
            payload = {"entries": split_rows}
        elif is_self_transfer:
            src_acc = chosen_payment
            tgt_acc = str(cand["target_account"]).strip()
            detail_base = cand["detail"] or f"定期自轉（來自 Gmail：{cand['subject'][:40]}）"
            payload = {
                "entries": [
                    {
                        "日期": cand["date"],
                        "時間": cand["time"],
                        "品項": f"轉帳至 {tgt_acc}",
                        "原幣別": cand["currency"],
                        "原幣金額": cand["original_amount"],
                        "付款方式": src_acc,
                        "分類": "系統/轉帳",
                        "必要性": "N/A",
                        "專案": chosen_project,
                        "交易類型": "轉帳",
                        "明細說明": detail_base,
                    },
                    {
                        "日期": cand["date"],
                        "時間": cand["time"],
                        "品項": f"轉帳自 {src_acc}",
                        "原幣別": cand["currency"],
                        "原幣金額": cand["original_amount"],
                        "付款方式": tgt_acc,
                        "分類": "系統/轉帳",
                        "必要性": "N/A",
                        "專案": chosen_project,
                        "交易類型": "收入",
                        "明細說明": detail_base,
                    },
                ]
            }
        else:
            payload = {
                "entries": [
                    {
                        "日期": cand["date"],
                        "時間": cand["time"],
                        "品項": chosen_item,
                        "原幣別": cand["currency"],
                        "原幣金額": cand["original_amount"],
                        "付款方式": chosen_payment,
                        "分類": chosen_cat,
                        "必要性": chosen_necessity,
                        "專案": chosen_project,
                        "交易類型": chosen_tx_type,
                        "明細說明": chosen_detail,
                    }
                ]
            }
        try:
            entries = _build_entries_for_ingest(payload, user_id=user_id)
        except Exception as exc:
            return {"status": "error", "message": f"驗證失敗：{exc}"}

        ok = send_to_webhook(entries[0], user_id=user_id) if len(entries) == 1 else (send_multiple_webhooks(entries, user_id=user_id)[1] == 0)
        if not ok:
            return {"status": "error", "message": "❌ 寫入 Notion 失敗"}

        tx_ids = [e.交易ID for e in entries if e.交易ID]
        if user_id and tx_ids:
            KVStore().set(_ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id), {"transaction_ids": tx_ids}, ttl=1800)
        _best_effort_sync_local_cache(entries)

        now_iso = datetime.now(TAIPEI_TZ).isoformat()
        with self._connect() as conn:
            if not is_multi_split and not is_self_transfer:
                conn.execute(
                    """
                    UPDATE gmail_candidates
                    SET status = 'booked', item = ?, payment_method = ?, category = ?,
                        necessity = ?, tx_type = ?, project = ?, detail = ?, resolved_at = ?
                    WHERE id = ?
                    """,
                    (
                        chosen_item,
                        chosen_payment,
                        chosen_cat,
                        chosen_necessity,
                        chosen_tx_type,
                        chosen_project,
                        chosen_detail,
                        now_iso,
                        int(candidate_id),
                    ),
                )
            else:
                conn.execute(
                    "UPDATE gmail_candidates SET status = 'booked', payment_method = ?, resolved_at = ? WHERE id = ?",
                    (chosen_payment, now_iso, int(candidate_id)),
                )
            mid = str(cand.get("message_id") or "")
            if mid.startswith("inv:"):
                inv_no = mid[4:]
                try:
                    conn.execute(
                        "UPDATE invoices SET match_status = 'booked', match_note = '已透過補記寫入 Notion' WHERE invoice_no = ?",
                        (inv_no,),
                    )
                except sqlite3.OperationalError:
                    pass

        e = entries[0]
        amt_s = f"{e.原幣別} {e.原幣金額:g}" if e.原幣別 != "TWD" else f"NT${round(e.原幣金額):,}"
        if is_self_transfer and len(entries) >= 2:
            msg = (
                f"✅ 已補記（雙分錄）｜{entries[0].付款方式} → {entries[1].付款方式} {amt_s}\n"
                f"• 轉出：{entries[0].付款方式}（轉帳）\n"
                f"• 轉入：{entries[1].付款方式}（收入）\n"
                f"日期：{e.日期}"
            )
        elif is_multi_split and len(entries) >= 2:
            total_sum = sum(float(x.原幣金額) for x in entries)
            lines_s = [
                f"• {x.品項} NT${round(x.原幣金額):,}（{x.分類}）"
                for x in entries
            ]
            msg = (
                f"✅ 已拆筆補記（共 {len(entries)} 筆同批次，合計 NT${round(total_sum):,}｜{e.付款方式}）\n"
                + "\n".join(lines_s)
                + f"\n日期：{e.日期}"
            )
        else:
            msg = f"✅ 已補記｜{e.品項} {amt_s}｜{e.付款方式}\n{e.分類} · {e.必要性}（{e.日期}）"
        return {
            "status": "ok",
            "transaction_ids": tx_ids,
            "message": msg,
        }

    def ignore_candidate(self, candidate_id: int) -> dict[str, Any]:
        cand = self.get_candidate(candidate_id)
        if not cand:
            return {"status": "error", "message": f"找不到候選紀錄 #{candidate_id}"}
        now_iso = datetime.now(TAIPEI_TZ).isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE gmail_candidates SET status = 'ignored', resolved_at = ? WHERE id = ?",
                (now_iso, int(candidate_id)),
            )
            mid = str(cand.get("message_id") or "")
            if mid.startswith("inv:"):
                inv_no = mid[4:]
                try:
                    conn.execute(
                        "UPDATE invoices SET match_status = 'ignored', match_note = '已手動忽略' WHERE invoice_no = ?",
                        (inv_no,),
                    )
                except sqlite3.OperationalError:
                    pass
        return {"status": "ok", "message": f"🗑️ 已忽略：{cand['item']}（{cand['date']}）"}

    def suggest_fields_for_context(
        self,
        *,
        item_text: str,
        date_str: str = "",
        currency: str = "TWD",
        original_amount: float = 0.0,
        current_payment: str | None = None,
        raw_item: str = "",
        raw_detail: str = "",
        raw_subject: str = "",
        fallback_category: str = "家庭/雜項",
        projects: list[str] | None = None,
    ) -> dict[str, Any]:
        """Use Gemini to infer category, necessity, project, tx_type, and optional payment for an edited item."""
        cleaned_input = (item_text or "").strip() or (raw_item or "").strip()
        if not cleaned_input:
            return {"status": "error", "message": "請先輸入品項內容"}

        allowed_cats = _load_allowed_categories()
        allowed_pays = [m for m in _get_canonical_methods() if m != "N/A"]

        # Build project list (put 日常 first, followed by recent dated & undated projects)
        raw_projects: list[str] = list(projects or [])
        if not raw_projects:
            try:
                opts = self.ledger.list_filter_options(scope="all")
                raw_projects.extend(list(opts.get("projects") or []))
            except Exception:
                pass
        raw_projects = list(dict.fromkeys([*default_projects(), *raw_projects]))
        recent_dated, undated = sort_projects_for_display(
            raw_projects,
            today=datetime.now(TAIPEI_TZ).date(),
            max_dated=8,
        )
        ordered_projects = ["日常"] + [p for p in (recent_dated + undated) if p != "日常"]

        # Fetch recent personal booking habits as few-shot context
        recent_examples: list[str] = []
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT date, item, category, project, necessity, payment_method, twd_amount
                    FROM transactions
                    WHERE archived = 0 AND tx_type = '支出'
                    ORDER BY date DESC
                    LIMIT 18
                    """
                ).fetchall()
            for r in rows:
                recent_examples.append(
                    f"- {r['date']} | {r['item']} | NT${round(float(r['twd_amount'] or 0))} | "
                    f"{r['category']} | 專案:{r['project'] or '日常'} | {r['necessity']} | {r['payment_method']}"
                )
        except Exception:
            pass

        examples_block = "\n".join(recent_examples) if recent_examples else "（無近期歷史紀錄）"
        private_hints = "".join(f"；{hint}" for hint in prompt_hints("categorization"))
        sys_prompt = f"""你是個人記帳分類助手。使用者正在核對一筆來自 Gmail／發票／信用卡帳單的待補記項目，並輸入了「實際品項或說明」（例如把銀行轉帳或帳單英文商店改成實際購買的商品，或補充用途／對象／專案）。
請根據使用者輸入的文字、原始交易脈絡，以及使用者近期真實記帳習慣，精準推測最適合的欄位，回傳單一 JSON（無 markdown 圍欄）：
{{
  "item": "精簡乾淨的品項名稱（若使用者文字中包含付款方式或專案詞，可整理成乾淨品項；否則保留原品項）",
  "category": "必須嚴格從允許分類清單中選一個最精準的分類",
  "necessity": "必要日常支出 / 想吃想買但合理 / 療癒性支出 / 衝動購物（提醒）；若為轉帳/提款/收入則填 N/A",
  "project": "從已知專案清單中選最合適的一個（若無特定行程/送禮/社團關聯，填 日常）",
  "tx_type": "支出 / 轉帳 / 收入 / 提款（若是購買商品/服務/餐飲/裝備即使透過銀行轉帳付款，tx_type 仍是 支出！）",
  "payment_method": "只有在使用者輸入文字明確提及特定付款方式（如星巴克、隨行卡、狗卡、Line Pay 等）或原本是 N/A 且可高度確定時才填允許清單名稱，否則填 null",
  "reason": "15字以內簡短分類依據"
}}

重要判斷原則：
1. 若使用者已把原本的「合庫轉帳 700 郵局」改成具體商品／服務（如登山裝備、團購食物、學費、房租、送禮），這代表「用轉帳方式付款的消費」，`tx_type` 必須是 `支出`、不可選 `系統/轉帳`！
2. 參考使用者近期記帳習慣來對應相同的分類與專案（例如登山裝備常歸 `行程/裝備` + `登山行程`；送禮歸 `禮物/外部贈送` + `紀念日/送禮`{private_hints}）。
3. 不可自創不在清單內的分類或付款方式。

允許分類：{"、".join(allowed_cats)}
已知專案（近期優先）：{"、".join(ordered_projects[:25])}
允許付款方式：{"、".join(allowed_pays)}

使用者近期記帳習慣參考：
{examples_block}
"""

        pay_now = (current_payment or "").strip() or "N/A"
        user_text = (
            f"使用者輸入的品項／說明：{cleaned_input}\n"
            f"交易日期：{date_str or ''}\n"
            f"金額：{currency or 'TWD'} {original_amount}\n"
            f"目前付款方式：{pay_now}\n"
            f"原始掃描品項：{raw_item or ''}\n"
            f"原始明細／主旨：{raw_detail or ''} ｜ {raw_subject or ''}"
        )

        raw = self._call_gemini_json(sys_prompt=sys_prompt, user_text=user_text)

        # Normalize & validate every field deterministically
        suggested_item = str(raw.get("item") or "").strip() or cleaned_input

        raw_cat = str(raw.get("category") or "").strip()
        if raw_cat in allowed_cats:
            suggested_cat = raw_cat
        elif raw_cat:
            resolved_cat = resolve_category_input(raw_cat, original_category=None)
            suggested_cat = resolved_cat if resolved_cat in allowed_cats else (fallback_category or "家庭/雜項")
        else:
            suggested_cat = fallback_category or "家庭/雜項"

        if suggested_cat == "系統/提款":
            suggested_tx_type = "提款"
        elif suggested_cat in ("系統/轉帳", "系統/換匯", "系統/繳卡費"):
            suggested_tx_type = "轉帳"
        elif suggested_cat.startswith("收入/"):
            suggested_tx_type = "收入"
        else:
            suggested_tx_type = "支出"

        raw_nec = str(raw.get("necessity") or "").strip()
        if suggested_tx_type == "支出":
            suggested_nec = raw_nec if is_allowed_necessity(raw_nec) else "必要日常支出"
        else:
            suggested_nec = "N/A"

        raw_proj = str(raw.get("project") or "").strip()
        if raw_proj in ordered_projects:
            suggested_proj = raw_proj
        elif raw_proj:
            best_proj = resolve_best_project(raw_proj, ordered_projects, today=datetime.now(TAIPEI_TZ).date())
            suggested_proj = best_proj or "日常"
        else:
            suggested_proj = "日常"

        raw_pay = str(raw.get("payment_method") or "").strip()
        suggested_pay = None
        if raw_pay and raw_pay.lower() not in ("null", "none", "n/a"):
            norm_pay = normalize_payment_method(raw_pay)
            if norm_pay in allowed_pays:
                suggested_pay = norm_pay

        reason = str(raw.get("reason") or "").strip()[:60]

        return {
            "status": "ok",
            "model": self.model,
            "suggestion": {
                "item": suggested_item,
                "category": suggested_cat,
                "necessity": suggested_nec,
                "project": suggested_proj,
                "tx_type": suggested_tx_type,
                "payment_method": suggested_pay,
                "reason": reason,
            },
        }

    def suggest_candidate_fields(
        self,
        candidate_id: int,
        *,
        item_text: str,
        current_payment: str | None = None,
        projects: list[str] | None = None,
    ) -> dict[str, Any]:
        """Use Gemini to infer category, necessity, project, tx_type, and optional payment from user-edited item text."""
        cand = self.get_candidate(candidate_id)
        if not cand:
            return {"status": "error", "message": f"找不到候選紀錄 #{candidate_id}"}

        return self.suggest_fields_for_context(
            item_text=item_text,
            date_str=str(cand.get("date") or ""),
            currency=str(cand.get("currency") or "TWD"),
            original_amount=float(cand.get("original_amount") or 0.0),
            current_payment=(current_payment or "").strip() or str(cand.get("payment_method") or "N/A"),
            raw_item=str(cand.get("item") or ""),
            raw_detail=str(cand.get("detail") or ""),
            raw_subject=str(cand.get("subject") or ""),
            fallback_category=str(cand.get("category") or "家庭/雜項"),
            projects=projects,
        )


def format_candidate_message(cand: dict[str, Any]) -> str:
    cur = cand.get("currency") or "TWD"
    orig = float(cand.get("original_amount") or 0)
    twd = round(float(cand.get("twd_estimate") or orig))
    amt_s = f"{cur} {orig:g}（約 NT${twd:,}）" if cur != "TWD" else f"NT${round(orig):,}"
    if str(cand.get("rule_mode") or "") == "self_transfer" and cand.get("target_account"):
        lines = [
            f"🔁 定期自轉（雙分錄）｜{cand.get('payment_method')} → {cand.get('target_account')} {amt_s}",
            f"• 日期：{cand.get('date')}｜按入帳將同時記「轉帳」+「收入」",
            f"• 分類：{cand.get('category')} · 專案：{cand.get('project') or '日常'}",
        ]
    elif str(cand.get("source_kind") or "") == "invoice_csv":
        tag = "🧾 雲端發票漏記（自動拆帳）" if str(cand.get("rule_mode") or "") == "multi_split" else "🧾 雲端發票漏記"
        lines = [
            f"{tag}｜{cand.get('item')} {amt_s}",
            f"• 日期：{cand.get('date')}｜付款：{cand.get('payment_method')}",
            f"• 分類：{cand.get('category')} · {cand.get('necessity')}",
        ]
    elif str(cand.get("source_kind") or "") == "statement_pdf":
        lines = [
            f"📑 帳單漏記｜{cand.get('item')} {amt_s}",
            f"• 日期：{cand.get('date')}｜付款：{cand.get('payment_method')}",
            f"• 建議分類：{cand.get('category')} · {cand.get('necessity')}",
        ]
    else:
        lines = [
            f"📩 疑似漏記｜{cand.get('item')} {amt_s}",
            f"• 日期：{cand.get('date')}｜付款：{cand.get('payment_method')}",
            f"• 建議分類：{cand.get('category')} · {cand.get('necessity')}",
        ]
    if cand.get("detail"):
        lines.append(f"• 備註：{cand['detail'][:80]}")
    if cand.get("subject"):
        lines.append(f"• 來源：{str(cand.get('subject') or '')[:55]}")
    return "\n".join(lines)


def format_missing_recurring_alert(missing_list: list[dict[str, Any]]) -> str:
    if not missing_list:
        return ""
    ym = missing_list[0].get("year_month") or ""
    lines = [f"⏰ 定期轉帳／扣款未偵測提醒（{ym}）"]
    for m in missing_list:
        amt_s = f"約 NT${round(float(m['expected_amount'])):,}" if m.get("expected_amount") else ""
        route = (
            f"{m['source_account']} → {m['target_account']}"
            if m.get("mode") == "self_transfer" and m.get("target_account")
            else str(m.get("source_account") or "")
        )
        lines.append(f"• {m['name']}（{route}，預定每月 {m['expected_day']} 號 {amt_s}）")
    lines.append("本月在 Gmail 與帳本皆尚未偵測到上述紀錄，請確認是否銀行年度預約到期，或至 /settings 調整規則。")
    return "\n".join(lines)
