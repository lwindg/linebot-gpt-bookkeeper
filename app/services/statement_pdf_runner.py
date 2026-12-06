# -*- coding: utf-8 -*-
"""Gmail monthly bank & credit-card PDF statement decryption and reconciliation runner.

- Discovers statement PDFs in Gmail via `gws` (matched by `.pdf` filename extension)
- Decrypts PDFs strictly locally using pypdf + ~/.openclaw/credentials/bank-pdf.passwords.json
- For credit cards: extracts structured lines with Gemini and runs existing `/cc`
  Notion reconciliation (`ensure_cc_statement_page` -> `notion_create_cc_statement_lines`
  -> `reconcile_statement`), then enqueues unmatched purchases for 1-tap booking.
- For bank consolidated statements: extracts missing fees/interest/debits/transfers,
  matches recurring rules, dedupes against local SQLite ledger, and enqueues missing items.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from pypdf import PdfReader

from app.assistant_cli import (
    _apply_sinopac_autobookkeeping,
    _backfill_missing_statement_dates,
    _drop_statement_lines_without_dates,
    _normalize_bank_name,
    _normalize_statement_line_payment_methods,
)
from app.config import NOTION_CC_STATEMENTS_DB_ID, NOTION_TOKEN
from app.services.automation_settings import (
    candidate_passwords_for_source,
    list_statement_sources,
    match_recurring_rule,
)
from app.services.fast_bookkeeper import _load_allowed_categories, load_gemini_api_key
from app.services.gmail_scanner import (
    GmailExpenseScanner,
    _gws_json,
    format_candidate_message,
)
from app.services.local_ledger import LocalLedger
from app.services.lock_service import LockService
from app.services.reconcile_statement import (
    _fetch_statement_lines,
    _notion_query,
    _rt_plain,
    _select_name,
    _title_plain,
    format_reconcile_summary,
    reconcile_statement,
)
from app.services.statement_image_handler import (
    TaishinStatementLine,
    ensure_cc_statement_page,
    notion_create_cc_statement_lines,
)
from app.shared.credit_card_config import get_bank_config

logger = logging.getLogger(__name__)

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
DEFAULT_STATEMENT_MODEL = "gemini-3.8-flash"
FALLBACK_STATEMENT_MODEL = "gemini-2.5-flash"
DEFAULT_TELEGRAM_CHAT_ID = "1000000001"
DEDICATED_TG_BOT_TOKEN_PATH = Path("/Users/example/.openclaw/credentials/bookkeeper-tg-bot.token")


def find_pdf_attachments(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Find all PDF attachments in a Gmail message payload (match by .pdf extension too)."""
    found: list[dict[str, Any]] = []

    def walk(part: dict[str, Any]) -> None:
        filename = str(part.get("filename") or "").strip()
        mime = str(part.get("mimeType") or "").lower()
        body = part.get("body") or {}
        att_id = str(body.get("attachmentId") or "").strip()
        size = int(body.get("size") or 0)
        if filename and att_id and (filename.lower().endswith(".pdf") or mime == "application/pdf"):
            found.append(
                {
                    "filename": filename,
                    "mime_type": mime,
                    "attachment_id": att_id,
                    "size": size,
                }
            )
        for sub in part.get("parts") or []:
            if isinstance(sub, dict):
                walk(sub)

    walk(payload or {})
    return found


def pick_best_pdf_attachment(attachments: list[dict[str, Any]], filename_pattern: str = "") -> dict[str, Any] | None:
    if not attachments:
        return None
    pat = (filename_pattern or "").strip().lower()
    # Avoid payment slips ("PaymentSlip" / "繳款聯") when a full statement PDF is present.
    non_slips = [
        a for a in attachments
        if not any(bad in a["filename"].lower() for bad in ("paymentslip", "繳款聯"))
    ]
    pool = non_slips or attachments
    if pat:
        matched = [a for a in pool if pat in a["filename"].lower()]
        if matched:
            return matched[0]
    return pool[0]


def decrypt_pdf_bytes(pdf_bytes: bytes, passwords: list[str]) -> dict[str, Any]:
    """Decrypt PDF locally in-memory and extract text. Never returns password values."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    encrypted = bool(reader.is_encrypted)
    unlocked = not encrypted

    if encrypted:
        for pw in passwords:
            if not pw:
                continue
            try:
                res = reader.decrypt(pw)
                if res:
                    unlocked = True
                    break
            except Exception:
                continue

    if not unlocked:
        return {
            "status": "wrong_password" if passwords else "no_password_configured",
            "encrypted": True,
            "page_count": 0,
            "text": "",
        }

    pages_text: list[str] = []
    for idx, page in enumerate(reader.pages):
        try:
            txt = (page.extract_text() or "").strip()
        except Exception as exc:
            logger.warning("Failed extracting page %s text: %s", idx + 1, exc)
            txt = ""
        if txt:
            pages_text.append(f"--- Page {idx + 1} ---\n{txt}")

    full_text = "\n\n".join(pages_text)
    return {
        "status": "unlocked" if encrypted else "not_encrypted",
        "encrypted": encrypted,
        "page_count": len(reader.pages),
        "text": full_text,
        "char_count": len(full_text),
    }


def map_card_hint_with_section_map(
    raw_hint: str | None,
    section_map: list[dict[str, Any]] | None,
    allowed_methods: list[str] | None = None,
) -> str | None:
    """Resolve raw PDF card header / hint to canonical payment method using credit_cards.yaml."""
    h = (raw_hint or "").strip()
    if not h:
        return None
    if allowed_methods and h in allowed_methods:
        return h
    h_low = h.lower()
    for rule in section_map or []:
        if not isinstance(rule, dict):
            continue
        pm = str(rule.get("payment_method") or "").strip()
        match_cfg = rule.get("match") or {}
        tokens = [str(t).strip().lower() for t in (match_cfg.get("contains_any") or []) if str(t).strip()]
        if pm and any(tok in h_low for tok in tokens):
            return pm
    return h


def list_existing_notion_statements() -> list[dict[str, str]]:
    """Fetch recent statement headers from Notion CC Statements DB (best-effort)."""
    if not NOTION_TOKEN or not NOTION_CC_STATEMENTS_DB_ID:
        return []
    try:
        rows: list[dict[str, Any]] = []
        cursor = None
        while True:
            payload: dict[str, Any] = {"page_size": 100}
            if cursor:
                payload["start_cursor"] = cursor
            data = _notion_query(NOTION_CC_STATEMENTS_DB_ID, payload)
            rows.extend(data.get("results") or [])
            if not data.get("has_more") or len(rows) >= 200:
                break
            cursor = data.get("next_cursor")
        out: list[dict[str, str]] = []
        for r in rows:
            p = r.get("properties") or {}
            out.append(
                {
                    "page_id": str(r.get("id") or ""),
                    "title": _title_plain(p.get("Name") or {}),
                    "bank": _select_name(p.get("銀行") or {}),
                    "statement_id": _rt_plain(p.get("帳單ID") or {}),
                }
            )
        return out
    except Exception as exc:
        logger.warning("Failed querying existing Notion statements: %s", exc)
        return []


def find_matching_notion_statements(
    existing: list[dict[str, str]],
    *,
    bank: str,
    bank_key: str,
    period: str,
) -> list[dict[str, str]]:
    """Return Notion statement rows that already represent the same bank + period."""
    matches: list[dict[str, str]] = []
    prefix = f"{bank_key}-{period}".lower()
    for row in existing:
        if row.get("bank") != bank:
            continue
        sid = str(row.get("statement_id") or "").lower()
        title = str(row.get("title") or "")
        if (prefix and prefix in sid) or (period and period in title):
            matches.append(row)
    return matches


def infer_period_from_metadata(subject: str, filename: str, email_date: str = "") -> str:
    """Best-effort YYYY-MM inference from statement subject/filename/date."""
    combined = f"{filename} {subject}"
    # YYYY年M月 or YYYY-MM or YYYY/M
    m_sep = re.search(r"(20\d{2})[-_/年]\s*(1[0-2]|0?[1-9])(?!\d)", combined)
    if m_sep:
        return f"{m_sep.group(1)}-{int(m_sep.group(2)):02d}"
    # Compact YYYYMM (e.g. 202611)
    m_compact = re.search(r"(20\d{2})(0[1-9]|1[0-2])", combined)
    if m_compact:
        return f"{m_compact.group(1)}-{m_compact.group(2)}"
    # ROC year like 115年10月 or 115年9月
    m_roc = re.search(r"(1\d{2})年\s*(1[0-2]|0?[1-9])\s*月", combined)
    if m_roc:
        return f"{int(m_roc.group(1)) + 1911:04d}-{int(m_roc.group(2)):02d}"
    m_roc2 = re.search(r"_(1\d{2})(0[1-9]|1[0-2])", combined)
    if m_roc2:
        return f"{int(m_roc2.group(1)) + 1911:04d}-{m_roc2.group(2)}"
    return datetime.now(TAIPEI_TZ).strftime("%Y-%m")


class StatementPdfRunner:
    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        api_key: str | None = None,
        model: str | None = None,
        password_path: Path | None = None,
        rules_path: Path | None = None,
    ):
        self.ledger = LocalLedger(db_path)
        self.scanner = GmailExpenseScanner(db_path=self.ledger.db_path)
        self.api_key = api_key or load_gemini_api_key()
        self.model = (model or os.getenv("FAST_BK_STATEMENT_MODEL", "") or DEFAULT_STATEMENT_MODEL).strip()
        self.fallback_model = FALLBACK_STATEMENT_MODEL
        self.password_path = password_path
        self.rules_path = rules_path
        self._init_tables()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.ledger.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_tables(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS statement_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id TEXT UNIQUE,
                    source_id TEXT,
                    bank TEXT,
                    kind TEXT,
                    period TEXT,
                    filename TEXT,
                    statement_id TEXT,
                    status TEXT,
                    lines_total INTEGER DEFAULT 0,
                    matched INTEGER DEFAULT 0,
                    ambiguous INTEGER DEFAULT 0,
                    unmatched INTEGER DEFAULT 0,
                    candidates_created INTEGER DEFAULT 0,
                    summary_json TEXT,
                    ran_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_sr_source ON statement_runs(source_id);
                """
            )

    def _get_source(self, source_id: str) -> dict[str, Any]:
        for s in list_statement_sources(self.rules_path, include_disabled=True):
            if str(s.get("id")) == str(source_id):
                return s
        raise ValueError(f"找不到帳單來源：{source_id}")

    def _get_runs_by_message_id(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM statement_runs ORDER BY ran_at DESC").fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            d = dict(r)
            try:
                d["summary"] = json.loads(d.get("summary_json") or "{}")
            except Exception:
                d["summary"] = {}
            out[str(d["message_id"])] = d
        return out

    def list_runs(self, *, limit: int = 30) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM statement_runs ORDER BY ran_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["summary"] = json.loads(d.get("summary_json") or "{}")
            except Exception:
                d["summary"] = {}
            out.append(d)
        return out

    def list_recent_statements(self, *, days: int = 50, source_id: str | None = None) -> list[dict[str, Any]]:
        sources = list_statement_sources(self.rules_path, include_disabled=False)
        if source_id:
            sources = [self._get_source(source_id)]
        runs_map = self._get_runs_by_message_id()
        existing_notion = list_existing_notion_statements() if not source_id else []

        def _fetch_for_source(src: dict[str, Any]) -> list[dict[str, Any]]:
            items: list[dict[str, Any]] = []
            q = f"newer_than:{max(1, int(days))}d ({src['query']})"
            try:
                listing = _gws_json(
                    [
                        "gmail",
                        "users",
                        "messages",
                        "list",
                        "--params",
                        json.dumps({"userId": "me", "q": q, "maxResults": 5}),
                    ]
                )
            except Exception as exc:
                logger.warning("Gmail search failed for %s: %s", src["id"], exc)
                return items

            for m in listing.get("messages") or []:
                mid = str(m.get("id") or "")
                if not mid:
                    continue
                try:
                    msg = _gws_json(
                        [
                            "gmail",
                            "users",
                            "messages",
                            "get",
                            "--params",
                            json.dumps({"userId": "me", "id": mid, "format": "full"}),
                        ]
                    )
                except Exception as exc:
                    logger.warning("Gmail get failed for %s: %s", mid, exc)
                    continue
                payload = msg.get("payload") or {}
                hdrs = {str(h.get("name", "")).lower(): str(h.get("value", "")) for h in (payload.get("headers") or [])}
                atts = find_pdf_attachments(payload)
                att = pick_best_pdf_attachment(atts, str(src.get("filename_pattern") or ""))
                if not att:
                    continue
                subject = hdrs.get("subject", "")
                email_date = hdrs.get("date", "")
                period = infer_period_from_metadata(subject, att["filename"], email_date)
                notion_existing: list[dict[str, str]] = []
                if src.get("kind") == "credit_card" and existing_notion:
                    b_norm = _normalize_bank_name(str(src.get("bank") or ""))
                    b_cfg = get_bank_config(b_norm)
                    if b_cfg:
                        notion_existing = find_matching_notion_statements(
                            existing_notion,
                            bank=b_norm,
                            bank_key=b_cfg.bank_key,
                            period=period,
                        )
                items.append(
                    {
                        "source_id": src["id"],
                        "bank": src["bank"],
                        "kind": src["kind"],
                        "label": src["label"],
                        "account_hint": src.get("account_hint") or "",
                        "message_id": mid,
                        "subject": subject,
                        "email_date": email_date,
                        "period": period,
                        "filename": att["filename"],
                        "attachment_id": att["attachment_id"],
                        "size": att["size"],
                        "run": runs_map.get(mid),
                        "notion_existing": notion_existing,
                    }
                )
            return items

        results: list[dict[str, Any]] = []
        if len(sources) <= 1:
            for src in sources:
                results.extend(_fetch_for_source(src))
        else:
            with ThreadPoolExecutor(max_workers=min(6, len(sources))) as ex:
                for batch in ex.map(_fetch_for_source, sources):
                    results.extend(batch)
        return results

    def _download_attachment_bytes(self, message_id: str, attachment_id: str) -> bytes:
        res = _gws_json(
            [
                "gmail",
                "users",
                "messages",
                "attachments",
                "get",
                "--params",
                json.dumps({"userId": "me", "messageId": message_id, "id": attachment_id}),
            ],
            timeout=45,
        )
        data = str(res.get("data") or "")
        if not data:
            raise RuntimeError("Empty attachment data returned from Gmail")
        pad = "=" * ((4 - len(data) % 4) % 4)
        return base64.urlsafe_b64decode(data + pad)

    def test_decrypt_source(self, source_id: str, *, days: int = 90) -> dict[str, Any]:
        src = self._get_source(source_id)
        stmts = self.list_recent_statements(days=days, source_id=source_id)
        if not stmts:
            return {
                "status": "no_statement_found",
                "source_id": source_id,
                "label": src["label"],
                "message": f"近 {days} 天內在 Gmail 找不到「{src['label']}」的 PDF 附件",
            }
        latest = stmts[0]
        pdf_bytes = self._download_attachment_bytes(latest["message_id"], latest["attachment_id"])
        passwords = candidate_passwords_for_source(source_id, password_path=self.password_path)
        dec = decrypt_pdf_bytes(pdf_bytes, passwords)
        if dec["status"] in ("unlocked", "not_encrypted"):
            return {
                "status": "ok",
                "decrypt_status": dec["status"],
                "source_id": source_id,
                "label": src["label"],
                "filename": latest["filename"],
                "period": latest["period"],
                "page_count": dec["page_count"],
                "char_count": dec["char_count"],
                "message": f"✅ 解密成功！{latest['filename']}（共 {dec['page_count']} 頁，抽出 {dec['char_count']} 字）",
            }
        if dec["status"] == "no_password_configured":
            return {
                "status": "error",
                "decrypt_status": dec["status"],
                "source_id": source_id,
                "label": src["label"],
                "filename": latest["filename"],
                "message": f"⚠️ {latest['filename']} 已加密，請先在上方填入預設密碼或此銀行的個別密碼",
            }
        return {
            "status": "error",
            "decrypt_status": dec["status"],
            "source_id": source_id,
            "label": src["label"],
            "filename": latest["filename"],
            "message": f"❌ 密碼不符，無法解開 {latest['filename']}（請確認此銀行是否使用生日或自訂密碼）",
        }

    def _call_gemini_json(self, *, system_prompt: str, user_text: str) -> dict[str, Any]:
        models = [self.model]
        if self.fallback_model and self.fallback_model != self.model:
            models.append(self.fallback_model)
        last_err: Exception | None = None
        for m in models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
            payload = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_text}]}],
                "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json"},
            }
            try:
                resp = requests.post(url, params={"key": self.api_key}, json=payload, timeout=90)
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
        raise last_err or RuntimeError("Gemini statement parsing failed")

    def _extract_cc_lines_from_text(
        self,
        *,
        bank: str,
        default_methods: list[str],
        section_map: list[dict[str, Any]] | None,
        period_hint: str,
        pdf_text: str,
    ) -> tuple[str, list[TaishinStatementLine]]:
        methods_str = "、".join(default_methods)
        mapping_hints: list[str] = []
        for rule in section_map or []:
            pm = str(rule.get("payment_method") or "").strip()
            toks = [str(t) for t in ((rule.get("match") or {}).get("contains_any") or []) if str(t).strip()]
            if pm and toks:
                mapping_hints.append(f"- 區塊標題含 {' / '.join(toks)} → card_hint 填 \"{pm}\"")
        mapping_block = ("\n卡別對照規則（請依每段消費所屬卡別標題填入標準名稱）：\n" + "\n".join(mapping_hints)) if mapping_hints else ""
        sys_prompt = f"""你是台灣信用卡月結帳單 PDF 解析器。
請從以下「{bank}」信用卡帳單文字抽出所有「實際交易明細列」（包含消費、退款、回饋折抵、國外交易手續費、前期繳款入帳等）。
忽略表頭、應繳總額摘要、循環利率、分期廣告、繳款聯條碼與注意事項。{mapping_block}

回傳單一 JSON（無 markdown 圍欄）：
{{
  "period": "YYYY-MM（此期帳單月份，若不確定用 {period_hint}）",
  "lines": [
    {{
      "card_hint": "請優先填入允許的標準卡別名稱：{methods_str}（若無法判斷則填該段卡別標題原文）",
      "trans_date": "YYYY-MM-DD（注意民國年 115 = 2026）",
      "post_date": "YYYY-MM-DD 或 null",
      "description": "完整消費明細說明",
      "twd_amount": 數字（消費為正數，退款/回饋/繳款入帳為負數）,
      "fx_date": "YYYY-MM-DD 或 null",
      "country": "兩碼國別如 TW/US/JP 或 null",
      "currency": "TWD/USD/JPY/EUR 等或 null",
      "foreign_amount": 外幣原金額數字或 null,
      "is_fee": true/false（國外交易服務費/手續費設 true）,
      "fee_reference_amount": 數字或 null
    }}
  ]
}}
"""
        data = self._call_gemini_json(system_prompt=sys_prompt, user_text=pdf_text[:45000])
        period = str(data.get("period") or period_hint).strip()[:7]
        if not re.match(r"^20\d{2}-(0[1-9]|1[0-2])$", period):
            period = period_hint
        raw_lines = data.get("lines") or []
        lines: list[TaishinStatementLine] = []
        for item in raw_lines:
            if not isinstance(item, dict):
                continue
            desc = str(item.get("description") or "").strip()
            if not desc:
                continue
            try:
                twd = float(item.get("twd_amount"))
            except Exception:
                continue
            fa = item.get("foreign_amount")
            try:
                fa_num = float(fa) if fa is not None and str(fa).strip() != "" else None
            except Exception:
                fa_num = None
            fra = item.get("fee_reference_amount")
            try:
                fra_num = float(fra) if fra is not None and str(fra).strip() != "" else None
            except Exception:
                fra_num = None
            lines.append(
                TaishinStatementLine(
                    card_hint=str(item.get("card_hint") or "").strip() or None,
                    trans_date=str(item.get("trans_date") or "").strip() or None,
                    post_date=str(item.get("post_date") or "").strip() or None,
                    description=desc,
                    twd_amount=twd,
                    fx_date=str(item.get("fx_date") or "").strip() or None,
                    country=str(item.get("country") or "").strip() or None,
                    currency=str(item.get("currency") or "TWD").strip().upper() or "TWD",
                    foreign_amount=fa_num,
                    is_fee=bool(item.get("is_fee", False)),
                    fee_reference_amount=fra_num,
                )
            )
        return period, lines

    def _classify_unmatched_items(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Batch-classify unmatched statement rows with Gemini for clean 1-tap booking."""
        if not items:
            return []
        cats = "、".join(_load_allowed_categories())
        sys_prompt = f"""你是記帳分類助手。請為每筆信用卡帳單未匹配消費填入最合適的品項名稱、分類與必要性。
回傳單一 JSON：
{{
  "items": [
    {{
      "index": 0,
      "品項": "簡潔易讀的商家名稱",
      "分類": "只能從允許分類選",
      "必要性": "必要日常支出 / 想吃想買但合理 / 療癒性支出 / 衝動購物（提醒）"
    }}
  ]
}}
允許分類：{cats}
"""
        compact = [
            {
                "index": i,
                "date": it.get("date"),
                "description": it.get("description"),
                "twd_amount": it.get("twd_amount"),
                "currency": it.get("currency"),
                "foreign_amount": it.get("foreign_amount"),
            }
            for i, it in enumerate(items)
        ]
        try:
            data = self._call_gemini_json(
                system_prompt=sys_prompt,
                user_text=json.dumps(compact, ensure_ascii=False),
            )
            by_idx = {
                int(x["index"]): x
                for x in (data.get("items") or [])
                if isinstance(x, dict) and x.get("index") is not None
            }
        except Exception as exc:
            logger.warning("Batch classification of unmatched CC lines failed: %s", exc)
            by_idx = {}

        out: list[dict[str, Any]] = []
        for i, it in enumerate(items):
            meta = by_idx.get(i) or {}
            merged = dict(it)
            merged["item"] = str(meta.get("品項") or it.get("description") or "").strip()[:60]
            merged["category"] = str(meta.get("分類") or "家庭/雜項").strip()
            merged["necessity"] = str(meta.get("必要性") or "必要日常支出").strip()
            out.append(merged)
        return out

    def _extract_bank_statement_entries(
        self,
        *,
        label: str,
        account_name: str,
        period_hint: str,
        pdf_text: str,
    ) -> tuple[str, list[dict[str, Any]]]:
        cats = "、".join(_load_allowed_categories())
        sys_prompt = f"""你是台灣銀行綜合對帳單 PDF 解析器。
目前解析的帳戶是「{account_name}」（{label}）。
請抽出帳單中的實際帳務交易（例如轉出、轉入、ACH 扣款、手續費、利息、薪轉、信用卡扣款、提款），忽略期初/期末餘額摘要與廣告。

回傳單一 JSON（無 markdown 圍欄）：
{{
  "period": "YYYY-MM（若不確定用 {period_hint}）",
  "entries": [
    {{
      "日期": "YYYY-MM-DD（注意民國年 115 = 2026）",
      "品項": "簡潔交易說明（含受款銀行或用途）",
      "方向": "out（支出/轉出/扣款）或 in（收入/利息/轉入）",
      "金額": 正數台幣金額,
      "分類": "只能從允許分類選（轉帳選 系統/轉帳、繳卡費選 系統/繳卡費、提款選 系統/提款、利息可選 個人/其他）",
      "必要性": "支出選必要度，轉帳/收入/繳卡費填 N/A",
      "明細說明": "原始備註/帳號末碼/行庫代碼"
    }}
  ]
}}
允許分類：{cats}
"""
        data = self._call_gemini_json(system_prompt=sys_prompt, user_text=pdf_text[:45000])
        period = str(data.get("period") or period_hint).strip()[:7]
        if not re.match(r"^20\d{2}-(0[1-9]|1[0-2])$", period):
            period = period_hint
        entries = [e for e in (data.get("entries") or []) if isinstance(e, dict)]
        return period, entries

    def _save_run(
        self,
        *,
        message_id: str,
        source_id: str,
        bank: str,
        kind: str,
        period: str,
        filename: str,
        statement_id: str,
        status: str,
        lines_total: int,
        matched: int,
        ambiguous: int,
        unmatched: int,
        candidates_created: int,
        summary: dict[str, Any],
    ) -> None:
        now_iso = datetime.now(TAIPEI_TZ).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO statement_runs (
                    message_id, source_id, bank, kind, period, filename, statement_id,
                    status, lines_total, matched, ambiguous, unmatched,
                    candidates_created, summary_json, ran_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_id) DO UPDATE SET
                    period = excluded.period,
                    statement_id = excluded.statement_id,
                    status = excluded.status,
                    lines_total = excluded.lines_total,
                    matched = excluded.matched,
                    ambiguous = excluded.ambiguous,
                    unmatched = excluded.unmatched,
                    candidates_created = excluded.candidates_created,
                    summary_json = excluded.summary_json,
                    ran_at = excluded.ran_at
                """,
                (
                    message_id,
                    source_id,
                    bank,
                    kind,
                    period,
                    filename,
                    statement_id,
                    status,
                    lines_total,
                    matched,
                    ambiguous,
                    unmatched,
                    candidates_created,
                    json.dumps(summary, ensure_ascii=False),
                    now_iso,
                ),
            )

    def _notify_telegram(self, *, chat_id: str, header: str, candidates: list[dict[str, Any]]) -> int:
        tok = os.getenv("BOOKKEEPER_TG_BOT_TOKEN", "").strip()
        if not tok and DEDICATED_TG_BOT_TOKEN_PATH.exists():
            tok = DEDICATED_TG_BOT_TOKEN_PATH.read_text(encoding="utf-8").strip()
        if not tok:
            return 0
        base = f"https://api.telegram.org/bot{tok}"
        requests.post(f"{base}/sendMessage", json={"chat_id": chat_id, "text": header}, timeout=15).raise_for_status()
        sent = 0
        for cand in candidates[:12]:
            cid = cand.get("id")
            if not cid:
                continue
            markup = {
                "inline_keyboard": [
                    [
                        {"text": "✅ 一鍵入帳", "callback_data": f"gmb:{cid}"},
                        {"text": "❌ 忽略", "callback_data": f"gmi:{cid}"},
                    ]
                ]
            }
            requests.post(
                f"{base}/sendMessage",
                json={"chat_id": chat_id, "text": format_candidate_message(cand), "reply_markup": markup},
                timeout=15,
            ).raise_for_status()
            sent += 1
        return sent

    def process_statement(
        self,
        *,
        source_id: str,
        message_id: str,
        user_id: str = DEFAULT_TELEGRAM_CHAT_ID,
        notify_telegram: bool = True,
        dry_run: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        src = self._get_source(source_id)
        msg = _gws_json(
            [
                "gmail",
                "users",
                "messages",
                "get",
                "--params",
                json.dumps({"userId": "me", "id": message_id, "format": "full"}),
            ]
        )
        payload = msg.get("payload") or {}
        hdrs = {str(h.get("name", "")).lower(): str(h.get("value", "")) for h in (payload.get("headers") or [])}
        subject = hdrs.get("subject", "")
        email_date = hdrs.get("date", "")
        att = pick_best_pdf_attachment(find_pdf_attachments(payload), str(src.get("filename_pattern") or ""))
        if not att:
            return {"status": "error", "message": "這封信件中找不到 PDF 附件"}

        pdf_bytes = self._download_attachment_bytes(message_id, att["attachment_id"])
        passwords = candidate_passwords_for_source(source_id, password_path=self.password_path)
        dec = decrypt_pdf_bytes(pdf_bytes, passwords)
        if dec["status"] not in ("unlocked", "not_encrypted"):
            return {
                "status": "error",
                "decrypt_status": dec["status"],
                "message": "PDF 解密失敗，請先在 /settings 設定正確密碼並測試解密",
            }
        if not dec["text"].strip():
            return {
                "status": "error",
                "message": "PDF 已解開，但未抽出文字（可能是純掃描圖檔）",
            }

        period_hint = infer_period_from_metadata(subject, att["filename"], email_date)

        if src["kind"] == "credit_card":
            return self._run_credit_card_reconcile(
                src=src,
                message_id=message_id,
                subject=subject,
                filename=att["filename"],
                period_hint=period_hint,
                pdf_text=dec["text"],
                user_id=user_id,
                notify_telegram=notify_telegram,
                dry_run=dry_run,
                force=force,
            )

        if src["kind"] == "bank_statement":
            return self._run_bank_statement_scan(
                src=src,
                message_id=message_id,
                subject=subject,
                filename=att["filename"],
                period_hint=period_hint,
                pdf_text=dec["text"],
                user_id=user_id,
                notify_telegram=notify_telegram,
                dry_run=dry_run,
            )

        return {"status": "error", "message": f"尚未支援此類帳單：{src['kind']}"}

    def _run_credit_card_reconcile(
        self,
        *,
        src: dict[str, Any],
        message_id: str,
        subject: str,
        filename: str,
        period_hint: str,
        pdf_text: str,
        user_id: str,
        notify_telegram: bool,
        dry_run: bool,
        force: bool = False,
    ) -> dict[str, Any]:
        bank = _normalize_bank_name(str(src["bank"]))
        cfg = get_bank_config(bank)
        if not cfg:
            return {"status": "error", "message": f"credit_cards.yaml 尚未設定銀行：{bank}"}

        if not dry_run and not force:
            existing_rows = find_matching_notion_statements(
                list_existing_notion_statements(),
                bank=bank,
                bank_key=cfg.bank_key,
                period=period_hint,
            )
            if existing_rows:
                ids_str = "、".join(r.get("statement_id") or r.get("title") or "" for r in existing_rows[:3])
                return {
                    "status": "already_exists",
                    "bank": bank,
                    "period": period_hint,
                    "filename": filename,
                    "existing_statements": existing_rows,
                    "message": (
                        f"⚠️ Notion 已有「{bank} {period_hint}」帳單紀錄（{ids_str}），"
                        "為避免與先前截圖或已對過帳單重複匯入，已自動略過。若確定要重新匯入請確認強制重跑。"
                    ),
                }

        period, lines = self._extract_cc_lines_from_text(
            bank=bank,
            default_methods=cfg.payment_methods_default,
            section_map=cfg.statement_section_map,
            period_hint=period_hint,
            pdf_text=pdf_text,
        )
        if not dry_run and not force and period != period_hint:
            existing_rows = find_matching_notion_statements(
                list_existing_notion_statements(),
                bank=bank,
                bank_key=cfg.bank_key,
                period=period,
            )
            if existing_rows:
                ids_str = "、".join(r.get("statement_id") or r.get("title") or "" for r in existing_rows[:3])
                return {
                    "status": "already_exists",
                    "bank": bank,
                    "period": period,
                    "filename": filename,
                    "existing_statements": existing_rows,
                    "message": (
                        f"⚠️ Notion 已有「{bank} {period}」帳單紀錄（{ids_str}），"
                        "為避免與先前截圖或已對過帳單重複匯入，已自動略過。"
                    ),
                }

        lines, dropped = _drop_statement_lines_without_dates(lines)
        lines = _backfill_missing_statement_dates(lines)
        if not lines:
            return {"status": "error", "message": f"從 {filename} 未解析出任何具日期的消費明細"}

        # Resolve section-header hints (e.g. Richart卡(原FlyGo鈦金商務) / 3900 -> FlyGo 信用卡)
        lines = [
            TaishinStatementLine(
                card_hint=map_card_hint_with_section_map(
                    ln.card_hint,
                    cfg.statement_section_map,
                    allowed_methods=cfg.payment_methods_default,
                ),
                trans_date=ln.trans_date,
                post_date=ln.post_date,
                description=ln.description,
                twd_amount=ln.twd_amount,
                fx_date=ln.fx_date,
                country=ln.country,
                currency=ln.currency,
                foreign_amount=ln.foreign_amount,
                is_fee=ln.is_fee,
                fee_reference_amount=ln.fee_reference_amount,
            )
            for ln in lines
        ]

        lock_service = LockService(user_id)
        card_aliases = lock_service.get_card_aliases(bank)
        lines = _normalize_statement_line_payment_methods(
            lines,
            allowed_payment_methods=list(cfg.payment_methods_default),
            card_aliases=card_aliases,
        )

        if dry_run:
            return {
                "status": "dry_run",
                "bank": bank,
                "period": period,
                "filename": filename,
                "lines_extracted": len(lines),
                "dropped_no_date": dropped,
                "sample_lines": [ln.__dict__ for ln in lines[:10]],
            }

        lock_service.set_reconcile_lock(bank=bank, period=period, payment_methods=cfg.payment_methods_default)
        try:
            lock_val = lock_service.get_reconcile_lock() or {}
            statement_id = str(lock_val["statement_id"])
            statement_page_id = ensure_cc_statement_page(
                statement_id=statement_id,
                period=period,
                bank=bank,
                source_note=f"gmail_pdf message_id={message_id} filename={filename}",
            )
            created_ids = notion_create_cc_statement_lines(
                statement_month=period,
                statement_id=statement_id,
                lines=lines,
                statement_page_id=statement_page_id,
            )
            if bank == "永豐":
                _apply_sinopac_autobookkeeping(
                    user_id=user_id,
                    statement_id=statement_id,
                    statement_month=period,
                    lines=lines,
                    line_page_ids=created_ids,
                    statement_page_id=statement_page_id,
                )
            summary = reconcile_statement(
                statement_id=statement_id,
                period=period,
                payment_methods=cfg.payment_methods_default,
                bank=bank,
            )
        finally:
            lock_service.remove_reconcile_lock()

        # Fetch unmatched non-fee, positive-charge rows from Notion to enqueue for 1-tap booking.
        notion_rows = _fetch_statement_lines(summary.statement_id)
        raw_unmatched: list[dict[str, Any]] = []
        for row in notion_rows:
            props = row.get("properties") or {}
            status_name = ((props.get("對帳狀態") or {}).get("select") or {}).get("name") or ""
            if status_name != "unmatched":
                continue
            is_fee = bool((props.get("是否手續費") or {}).get("checkbox") is True)
            if is_fee:
                continue
            twd = (props.get("新臺幣金額") or {}).get("number")
            if twd is None or float(twd) <= 0:
                continue
            rt = (props.get("消費明細") or {}).get("rich_text") or []
            desc = (rt[0].get("plain_text") if rt else "") or ""
            if not desc:
                t_arr = (props.get("Name") or {}).get("title") or []
                desc = (t_arr[0].get("plain_text") if t_arr else "") or ""
            date_s = ((props.get("消費日") or {}).get("date") or {}).get("start") or ""
            pay_s = ((props.get("付款方式") or {}).get("select") or {}).get("name") or (
                cfg.payment_methods_default[0] if cfg.payment_methods_default else "N/A"
            )
            cur_s = ((props.get("幣別") or {}).get("select") or {}).get("name") or "TWD"
            fa = (props.get("外幣金額") or {}).get("number")
            raw_unmatched.append(
                {
                    "date": str(date_s)[:10] or datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d"),
                    "description": desc,
                    "twd_amount": float(twd),
                    "payment_method": pay_s,
                    "currency": cur_s.upper(),
                    "foreign_amount": float(fa) if fa is not None else None,
                }
            )

        # Enrich unmatched rows with local cloud invoice pool item details (3-layer lookup!)
        try:
            from app.services.invoice_importer import InvoiceImporter, format_invoice_items_brief

            inv_pool = InvoiceImporter(db_path=self.ledger.db_path)
            for u in raw_unmatched:
                hits = inv_pool.lookup_for_transaction(
                    date_str=u["date"],
                    twd_amount=u["twd_amount"],
                    currency=u["currency"],
                    original_amount=u.get("foreign_amount"),
                )
                if hits:
                    u["invoice_brief"] = format_invoice_items_brief(hits[0])
                    u["description"] = f"{u['description']}（發票明細：{u['invoice_brief']}）"
        except Exception as exc:
            logger.warning("Invoice pool enrichment failed: %s", exc)

        classified = self._classify_unmatched_items(raw_unmatched)
        created_candidates: list[dict[str, Any]] = []
        for it in classified:
            cur = it["currency"]
            orig = it["foreign_amount"] if (cur != "TWD" and it["foreign_amount"]) else it["twd_amount"]
            if self.scanner._has_similar_pending_candidate(
                date_str=it["date"],
                currency=cur,
                original_amount=orig,
                twd_estimate=it["twd_amount"],
            ):
                continue
            cand = {
                "message_id": f"stmt:{message_id}:{len(created_candidates)}",
                "date": it["date"],
                "time": None,
                "item": it["item"],
                "currency": cur,
                "original_amount": orig,
                "twd_estimate": it["twd_amount"],
                "payment_method": it["payment_method"],
                "category": it["category"],
                "necessity": it["necessity"],
                "project": "日常",
                "tx_type": "支出",
                "detail": f"{bank} {period} 帳單未匹配：{it['description'][:60]}",
                "sender": src["label"],
                "subject": f"{bank} {period} 信用卡帳單 ({filename})",
                "rule_id": "",
                "rule_mode": "",
                "target_account": "",
                "source_kind": "statement_pdf",
            }
            cand["id"] = self.scanner.create_manual_candidate(cand)
            created_candidates.append(cand)

        result_payload = {
            "status": "ok",
            "bank": bank,
            "period": period,
            "filename": filename,
            "statement_id": summary.statement_id,
            "lines_total": summary.statement_lines_total,
            "matched": summary.matched,
            "ambiguous": summary.ambiguous,
            "unmatched": summary.unmatched,
            "candidates_created": len(created_candidates),
            "summary_text": format_reconcile_summary(summary),
            "unmatched_candidates": created_candidates,
        }
        self._save_run(
            message_id=message_id,
            source_id=src["id"],
            bank=bank,
            kind="credit_card",
            period=period,
            filename=filename,
            statement_id=summary.statement_id,
            status="ok",
            lines_total=summary.statement_lines_total,
            matched=summary.matched,
            ambiguous=summary.ambiguous,
            unmatched=summary.unmatched,
            candidates_created=len(created_candidates),
            summary=result_payload,
        )

        if notify_telegram:
            header = (
                f"💳 {src['label']} {period} 自動對帳完成\n"
                f"• 明細總數：{summary.statement_lines_total}｜已匹配：{summary.matched}\n"
                f"• 需人工確認：{summary.ambiguous}｜未匹配：{summary.unmatched}\n"
                f"• 新增漏記補記候選：{len(created_candidates)} 筆"
            )
            result_payload["pushed_to_telegram"] = self._notify_telegram(
                chat_id=str(user_id),
                header=header,
                candidates=created_candidates,
            )
        return result_payload

    def _run_bank_statement_scan(
        self,
        *,
        src: dict[str, Any],
        message_id: str,
        subject: str,
        filename: str,
        period_hint: str,
        pdf_text: str,
        user_id: str,
        notify_telegram: bool,
        dry_run: bool,
    ) -> dict[str, Any]:
        account_name = str(src.get("account_hint") or src["bank"])
        try:
            self.ledger.sync_from_notion(full=False)
        except Exception as exc:
            logger.warning("Notion sync before bank statement scan failed: %s", exc)

        period, entries = self._extract_bank_statement_entries(
            label=src["label"],
            account_name=account_name,
            period_hint=period_hint,
            pdf_text=pdf_text,
        )
        if dry_run:
            return {
                "status": "dry_run",
                "bank": src["bank"],
                "period": period,
                "filename": filename,
                "entries_extracted": len(entries),
                "sample_entries": entries[:15],
            }

        matched_existing = 0
        created_candidates: list[dict[str, Any]] = []
        for e in entries:
            date_str = str(e.get("日期") or "").strip()[:10]
            item = str(e.get("品項") or "").strip()
            direction = str(e.get("方向") or "out").strip().lower()
            try:
                amt = abs(float(e.get("金額") or 0))
            except Exception:
                amt = 0.0
            if not item or amt <= 0:
                continue

            if self.scanner._is_already_in_ledger(
                date_str=date_str,
                currency="TWD",
                original_amount=amt,
                twd_estimate=amt,
            ):
                matched_existing += 1
                continue

            if self.scanner._has_similar_pending_candidate(
                date_str=date_str,
                currency="TWD",
                original_amount=amt,
                twd_estimate=amt,
            ):
                continue

            detail_str = str(e.get("明細說明") or "").strip()
            cat_str = str(e.get("分類") or "家庭/雜項").strip()
            rule = match_recurring_rule(
                payment_method=account_name,
                searchable_text=f"{item}\n{detail_str}\n{subject}",
                amount=amt,
            )
            rule_id = ""
            rule_mode = ""
            target_account = ""
            project_str = "日常"
            if rule:
                rule_id = str(rule.get("id") or "")
                rule_mode = str(rule.get("mode") or "")
                project_str = str(rule.get("project") or "日常")
                if rule_mode == "self_transfer":
                    target_account = str(rule.get("target_account") or "")
                    item = f"{account_name} → {target_account}"
                    cat_str = "系統/轉帳"
                    necessity_str = "N/A"
                    tx_type_str = "轉帳"
                else:
                    item = str(rule.get("name") or item)
                    cat_str = str(rule.get("category") or cat_str)
                    necessity_str = str(rule.get("necessity") or "必要日常支出")
                    tx_type_str = "支出"
            else:
                if direction == "in":
                    tx_type_str = "收入"
                    necessity_str = "N/A"
                elif cat_str in ("系統/轉帳", "系統/提款", "系統/換匯", "系統/繳卡費"):
                    tx_type_str = "轉帳"
                    necessity_str = "N/A"
                else:
                    tx_type_str = "支出"
                    necessity_str = str(e.get("必要性") or "必要日常支出").strip()

            cand = {
                "message_id": f"bank:{message_id}:{len(created_candidates)}",
                "date": date_str or datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d"),
                "time": None,
                "item": item,
                "currency": "TWD",
                "original_amount": amt,
                "twd_estimate": amt,
                "payment_method": account_name,
                "category": cat_str,
                "necessity": necessity_str,
                "project": project_str,
                "tx_type": tx_type_str,
                "detail": detail_str,
                "sender": src["label"],
                "subject": f"{src['label']} {period} ({filename})",
                "rule_id": rule_id,
                "rule_mode": rule_mode,
                "target_account": target_account,
                "source_kind": "statement_pdf",
            }
            cand["id"] = self.scanner.create_manual_candidate(cand)
            created_candidates.append(cand)

        result_payload = {
            "status": "ok",
            "bank": src["bank"],
            "period": period,
            "filename": filename,
            "statement_id": f"bank-{src['id']}-{period}",
            "lines_total": len(entries),
            "matched": matched_existing,
            "ambiguous": 0,
            "unmatched": len(created_candidates),
            "candidates_created": len(created_candidates),
            "unmatched_candidates": created_candidates,
        }
        self._save_run(
            message_id=message_id,
            source_id=src["id"],
            bank=src["bank"],
            kind="bank_statement",
            period=period,
            filename=filename,
            statement_id=result_payload["statement_id"],
            status="ok",
            lines_total=len(entries),
            matched=matched_existing,
            ambiguous=0,
            unmatched=len(created_candidates),
            candidates_created=len(created_candidates),
            summary=result_payload,
        )
        if notify_telegram and created_candidates:
            header = (
                f"🏦 {src['label']} {period} 補漏掃描完成\n"
                f"• 抽出明細：{len(entries)} 筆｜已入帳：{matched_existing} 筆\n"
                f"• 疑似漏記：{len(created_candidates)} 筆"
            )
            result_payload["pushed_to_telegram"] = self._notify_telegram(
                chat_id=str(user_id),
                header=header,
                candidates=created_candidates,
            )
        return result_payload
