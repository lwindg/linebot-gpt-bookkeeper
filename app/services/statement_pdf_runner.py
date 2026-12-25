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
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from pypdf import PdfReader

from app.assistant_cli import (
    _ASSISTANT_LAST_CREATED_KEY,
    _apply_sinopac_autobookkeeping,
    _backfill_missing_statement_dates,
    _best_effort_sync_local_cache,
    _build_entries_for_ingest,
    _drop_statement_lines_without_dates,
    _fetch_ledger_page_ids_by_transaction_ids,
    _link_statement_line_to_ledger,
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
    _parse_gmail_message_time,
    format_candidate_message,
)
from app.services.kv_store import KVStore
from app.services.local_ledger import LocalLedger
from app.services.lock_service import LockService
from app.services.reconcile_statement import (
    _date as _notion_date,
    _fetch_statement_lines,
    _is_cashback_or_rebate_desc,
    _is_payment_ack_line,
    _notion_get_page,
    _notion_patch_page,
    _notion_query,
    _number as _notion_number,
    _rt_plain,
    _select_name,
    _should_ignore_negative_transfer,
    _title_plain,
    format_reconcile_summary,
    reconcile_statement,
)
from app.services.statement_image_handler import (
    TaishinStatementLine,
    ensure_cc_statement_page,
    notion_create_cc_statement_lines,
)
from app.services.webhook_sender import send_multiple_webhooks, send_to_webhook
from app.shared.category_resolver import resolve_category_autocorrect
from app.shared.credit_card_config import get_bank_config
from app.shared.necessity_resolver import is_allowed_necessity
from app.shared.private_config import CREDENTIALS_HOME, telegram_user_id

logger = logging.getLogger(__name__)

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
DEFAULT_STATEMENT_MODEL = "gemini-3.8-flash"
FALLBACK_STATEMENT_MODEL = "gemini-2.5-flash"
DEFAULT_TELEGRAM_CHAT_ID = telegram_user_id()
DEDICATED_TG_BOT_TOKEN_PATH = CREDENTIALS_HOME / "credentials" / "bookkeeper-tg-bot.token"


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


def _extract_period_from_statement_ref(statement_id: str, title: str = "") -> str:
    combined = f"{statement_id} {title}"
    m = re.search(r"(20\d{2})[-/](0[1-9]|1[0-2])", combined)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return ""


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
            title = _title_plain(p.get("Name") or {})
            sid = _rt_plain(p.get("帳單ID") or {})
            imp_dt = ((p.get("匯入時間") or {}).get("date") or {}).get("start") or str(r.get("created_time") or "")
            note = _rt_plain(p.get("備註") or {})
            out.append(
                {
                    "page_id": str(r.get("id") or ""),
                    "title": title,
                    "bank": _select_name(p.get("銀行") or {}),
                    "statement_id": sid,
                    "period": _extract_period_from_statement_ref(sid, title),
                    "imported_at": str(imp_dt),
                    "note": note,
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


def _parse_optional_amount(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return round(float(value), 2)
    s = str(value).strip()
    if not s:
        return None
    s = re.sub(r"(?i)nt\$|twd|\$|元|,", "", s).strip()
    try:
        return round(float(s), 2)
    except Exception:
        return None


def _parse_optional_iso_date(value: Any) -> str | None:
    s = str(value or "").strip()
    if not s:
        return None
    m_iso = re.search(r"(20\d{2})[-/年.]\s*(1[0-2]|0?[1-9])[-/月.]\s*(3[01]|[12]\d|0?[1-9])", s)
    if m_iso:
        return f"{int(m_iso.group(1)):04d}-{int(m_iso.group(2)):02d}-{int(m_iso.group(3)):02d}"
    m_roc = re.search(r"(1\d{2})[-/年.]\s*(1[0-2]|0?[1-9])[-/月.]\s*(3[01]|[12]\d|0?[1-9])", s)
    if m_roc:
        return f"{int(m_roc.group(1)) + 1911:04d}-{int(m_roc.group(2)):02d}-{int(m_roc.group(3)):02d}"
    return None


def normalize_billing_summary(raw: Any) -> dict[str, Any]:
    """Normalize statement billing header fields (total due, due date, etc.)."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key in (
        "total_due",
        "minimum_payment",
        "previous_balance",
        "payment_received",
        "new_charges_total",
    ):
        val = _parse_optional_amount(raw.get(key))
        if val is not None:
            out[key] = val
    for key in ("due_date", "statement_date"):
        val_d = _parse_optional_iso_date(raw.get(key))
        if val_d is not None:
            out[key] = val_d
    return out


def _is_statement_payment_settlement_line(desc: str, twd_amount: float | None) -> bool:
    if _is_payment_ack_line(desc, amount_twd=twd_amount):
        return True
    if _should_ignore_negative_transfer(amount_twd=twd_amount, desc=desc):
        return True
    return False


def compute_statement_line_totals(items: list[dict[str, Any]]) -> dict[str, float]:
    """Compute statement charges, credits/rebates, net lines total, and payment-ack sum."""
    charges_total = 0.0
    credits_total = 0.0
    payment_ack_total = 0.0
    for it in items:
        amt = _parse_optional_amount(it.get("twd_amount"))
        if amt is None:
            continue
        desc = str(it.get("description") or "")
        if _is_statement_payment_settlement_line(desc, amt):
            payment_ack_total += amt
            continue
        if amt > 0:
            charges_total += amt
        elif amt < 0:
            credits_total += amt
    return {
        "charges_total": round(charges_total, 2),
        "credits_total": round(credits_total, 2),
        "net_lines_total": round(charges_total + credits_total, 2),
        "payment_ack_total": round(payment_ack_total, 2),
    }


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
        self.api_key = api_key or load_gemini_api_key()
        self.scanner = GmailExpenseScanner(db_path=self.ledger.db_path, api_key=self.api_key)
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
                email_time = _parse_gmail_message_time(msg, email_date)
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
                        "email_time": email_time,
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

        if not source_id:
            try:
                now_iso = datetime.now(TAIPEI_TZ).isoformat()
                days_key = str(max(1, int(days)))
                latest_stmt_time = max((str(r.get("email_time") or "") for r in results), default="")
                self.ledger.set_meta("last_statement_list_at", now_iso)
                self.ledger.set_meta("last_statement_list_days", days_key)
                self.ledger.set_meta("last_statement_list_count", str(len(results)))
                if latest_stmt_time:
                    self.ledger.set_meta("last_statement_latest_email_at", latest_stmt_time)
                self._save_recent_statements_cache(days=int(days_key), fetched_at=now_iso, items=results)
            except Exception as exc:
                logger.warning("Failed persisting statement list scan meta: %s", exc)

        return results

    def _save_recent_statements_cache(self, *, days: int, fetched_at: str, items: list[dict[str, Any]]) -> None:
        raw_prev = self.ledger.get_meta("recent_statements_cache_json") or ""
        try:
            cache_map = json.loads(raw_prev) if raw_prev else {}
            if not isinstance(cache_map, dict):
                cache_map = {}
        except Exception:
            cache_map = {}
        # Strip transient `run` snapshot before persisting; fresh runs are overlaid on read.
        compact_items = [{k: v for k, v in it.items() if k != "run"} for it in items]
        cache_map[str(max(1, int(days)))] = {
            "fetched_at": fetched_at,
            "days": max(1, int(days)),
            "items": compact_items,
        }
        # Keep only the most recent 4 day-buckets
        if len(cache_map) > 4:
            sorted_keys = sorted(
                cache_map.keys(),
                key=lambda k: str((cache_map.get(k) or {}).get("fetched_at") or ""),
                reverse=True,
            )
            cache_map = {k: cache_map[k] for k in sorted_keys[:4]}
        self.ledger.set_meta("recent_statements_cache_json", json.dumps(cache_map, ensure_ascii=False))

    def get_cached_recent_statements(
        self,
        *,
        days: int = 50,
        max_age_seconds: int = 1800,
    ) -> dict[str, Any] | None:
        """Return recently scanned Gmail statements from local SQLite cache with fresh run statuses."""
        raw = self.ledger.get_meta("recent_statements_cache_json") or ""
        if not raw:
            return None
        try:
            cache_map = json.loads(raw)
        except Exception:
            return None
        if not isinstance(cache_map, dict):
            return None
        entry = cache_map.get(str(max(1, int(days))))
        if not isinstance(entry, dict):
            return None
        fetched_at_s = str(entry.get("fetched_at") or "").strip()
        if not fetched_at_s:
            return None
        try:
            fetched_dt = datetime.fromisoformat(fetched_at_s)
            if fetched_dt.tzinfo is None:
                fetched_dt = fetched_dt.replace(tzinfo=TAIPEI_TZ)
            age_sec = (datetime.now(TAIPEI_TZ) - fetched_dt).total_seconds()
        except Exception:
            return None
        if max_age_seconds > 0 and age_sec > max_age_seconds:
            return None
        runs_map = self._get_runs_by_message_id()
        out_items: list[dict[str, Any]] = []
        for raw_it in entry.get("items") or []:
            if not isinstance(raw_it, dict):
                continue
            it = dict(raw_it)
            mid = str(it.get("message_id") or "")
            it["run"] = runs_map.get(mid)
            out_items.append(it)
        return {
            "fetched_at": fetched_at_s,
            "days": int(entry.get("days") or days),
            "statements": out_items,
        }

    def mark_statement_completed(
        self,
        *,
        source_id: str = "",
        message_id: str = "",
        bank: str = "",
        period: str = "",
        filename: str = "",
        statement_id: str = "",
        kind: str = "credit_card",
        note: str = "manual_completed",
    ) -> dict[str, Any]:
        """Mark a statement (whether imported or not yet run via /cc) as manually completed."""
        now_iso = datetime.now(TAIPEI_TZ).isoformat()
        eff_mid = str(message_id or "").strip()
        eff_sid = str(statement_id or "").strip()
        existing: dict[str, Any] | None = None
        if eff_mid:
            existing = self._get_runs_by_message_id().get(eff_mid)
        if not existing and eff_sid:
            existing = self._get_run_by_statement_id(eff_sid)

        if existing:
            summary = dict(existing.get("summary") or {})
            summary["manual_completed"] = True
            summary["completed_at"] = now_iso
            summary["completed_note"] = note
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE statement_runs
                    SET status = 'completed', summary_json = ?, ran_at = ?
                    WHERE id = ?
                    """,
                    (json.dumps(summary, ensure_ascii=False), now_iso, int(existing["id"])),
                )
            updated_run = dict(existing)
            updated_run["status"] = "completed"
            updated_run["summary"] = summary
            updated_run["ran_at"] = now_iso
            return {
                "status": "ok",
                "run": updated_run,
                "message": f"✅ 已將「{updated_run.get('bank') or bank} {updated_run.get('period') or period}」標記為已完成",
            }

        cache_mid = eff_mid or (f"notion:{eff_sid}" if eff_sid else f"manual:{source_id}:{bank}:{period}")
        eff_bank = str(bank or "").strip()
        if not eff_bank and source_id:
            try:
                eff_bank = str(self._get_source(source_id).get("bank") or "")
            except Exception:
                pass
        eff_period = str(period or "").strip() or _extract_period_from_statement_ref(eff_sid)
        summary = {
            "manual_completed": True,
            "completed_at": now_iso,
            "completed_note": note,
        }
        if eff_sid:
            summary["statement_id"] = eff_sid
        self._save_run(
            message_id=cache_mid,
            source_id=str(source_id or "").strip(),
            bank=eff_bank,
            kind=str(kind or "credit_card"),
            period=eff_period,
            filename=str(filename or "").strip(),
            statement_id=eff_sid,
            status="completed",
            lines_total=0,
            matched=0,
            ambiguous=0,
            unmatched=0,
            candidates_created=0,
            summary=summary,
        )
        saved_run = self._get_runs_by_message_id().get(cache_mid)
        return {
            "status": "ok",
            "run": saved_run,
            "message": f"✅ 已將「{eff_bank} {eff_period}」標記為已完成",
        }

    def unmark_statement_completed(
        self,
        *,
        message_id: str = "",
        statement_id: str = "",
    ) -> dict[str, Any]:
        """Revert manual completed flag; deletes placeholder run if never imported to Notion."""
        eff_mid = str(message_id or "").strip()
        eff_sid = str(statement_id or "").strip()
        existing: dict[str, Any] | None = None
        if eff_mid:
            existing = self._get_runs_by_message_id().get(eff_mid)
        if not existing and eff_sid:
            existing = self._get_run_by_statement_id(eff_sid)
        if not existing:
            return {"status": "ok", "run": None, "message": "↩️ 已恢復為未完成"}

        has_stmt_id = bool(str(existing.get("statement_id") or "").strip())
        if not has_stmt_id:
            with self._connect() as conn:
                conn.execute("DELETE FROM statement_runs WHERE id = ?", (int(existing["id"]),))
            return {
                "status": "ok",
                "run": None,
                "message": f"↩️ 已取消「{existing.get('bank') or ''} {existing.get('period') or ''}」的已完成標記",
            }

        summary = dict(existing.get("summary") or {})
        summary.pop("manual_completed", None)
        summary.pop("completed_at", None)
        summary.pop("completed_note", None)
        with self._connect() as conn:
            conn.execute(
                "UPDATE statement_runs SET status = 'ok', summary_json = ? WHERE id = ?",
                (json.dumps(summary, ensure_ascii=False), int(existing["id"])),
            )
        reopened = dict(existing)
        reopened["status"] = "ok"
        reopened["summary"] = summary
        return {
            "status": "ok",
            "run": reopened,
            "message": f"↩️ 已取消「{existing.get('bank') or ''} {existing.get('period') or ''}」的已完成標記",
        }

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
    ) -> tuple[str, list[TaishinStatementLine], dict[str, Any]]:
        methods_str = "、".join(default_methods)
        mapping_hints: list[str] = []
        for rule in section_map or []:
            pm = str(rule.get("payment_method") or "").strip()
            toks = [str(t) for t in ((rule.get("match") or {}).get("contains_any") or []) if str(t).strip()]
            if pm and toks:
                mapping_hints.append(f"- 區塊標題含 {' / '.join(toks)} → card_hint 填 \"{pm}\"")
        mapping_block = ("\n卡別對照規則（請依每段消費所屬卡別標題填入標準名稱）：\n" + "\n".join(mapping_hints)) if mapping_hints else ""
        sys_prompt = f"""你是台灣信用卡月結帳單 PDF 解析器。
請從以下「{bank}」信用卡帳單文字抽出兩部分資訊：
1. `billing_summary`：整張帳單的繳款摘要（本期應繳總金額、最低應繳金額、繳款截止日、結帳日、上期應繳、已繳金額、本期新增消費）。
2. `lines`：所有「實際交易明細列」（包含消費、退款、回饋折抵、國外交易手續費、前期繳款入帳等）；明細列內忽略表頭、小計/總計列、循環利率、分期廣告、繳款聯條碼與注意事項。{mapping_block}

回傳單一 JSON（無 markdown 圍欄）：
{{
  "period": "YYYY-MM（此期帳單月份，若不確定用 {period_hint}）",
  "billing_summary": {{
    "total_due": 本期應繳總金額數字或 null（整張帳單需繳納的總額，例如「本期應繳總額」「應繳總金額」「本期應繳金額」；若溢繳請保留負數）,
    "minimum_payment": 最低應繳金額數字或 null,
    "due_date": "YYYY-MM-DD（繳款截止日，注意民國年 115 = 2026）或 null",
    "statement_date": "YYYY-MM-DD（結帳日）或 null",
    "previous_balance": 上期應繳總額數字或 null,
    "payment_received": 上期已繳金額數字或 null,
    "new_charges_total": 本期新增消費/調整合計數字或 null
  }},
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
        billing_summary = normalize_billing_summary(data.get("billing_summary"))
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
        return period, lines, billing_summary

    def _extract_cc_billing_summary_from_text(self, *, bank: str, pdf_text: str) -> dict[str, Any]:
        """Lightweight extraction of billing summary (total due, due date) for existing runs."""
        sys_prompt = f"""你是台灣信用卡帳單摘要抽取器。
請從以下「{bank}」信用卡帳單文字抽出繳款資訊，回傳單一 JSON（無 markdown 圍欄）：
{{
  "total_due": 本期應繳總金額數字或 null（整張帳單需繳納的總額，例如「本期應繳總額」「應繳總金額」「本期應繳金額」；若溢繳請保留負數）,
  "minimum_payment": 最低應繳金額數字或 null,
  "due_date": "YYYY-MM-DD（繳款截止日，注意民國年 115 = 2026）或 null",
  "statement_date": "YYYY-MM-DD（結帳日）或 null",
  "previous_balance": 上期應繳總額數字或 null,
  "payment_received": 上期已繳金額數字或 null,
  "new_charges_total": 本期新增消費/調整合計數字或 null
}}
"""
        data = self._call_gemini_json(system_prompt=sys_prompt, user_text=pdf_text[:20000])
        return normalize_billing_summary(data)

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
            raw_cat = str(meta.get("分類") or "家庭/雜項").strip()
            merged["category"] = resolve_category_autocorrect(raw_cat, fallback="家庭/雜項", context_text=merged["item"])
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
      "分類": "只能從允許分類選（轉帳選 系統/轉帳、繳卡費選 系統/繳卡費、提款選 系統/提款、利息可選 收入/其他）",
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

        period, lines, billing_summary = self._extract_cc_lines_from_text(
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
                "billing_summary": billing_summary,
                "computed_totals": compute_statement_line_totals(
                    [{"description": ln.description, "twd_amount": ln.twd_amount} for ln in lines]
                ),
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
        parsed_notion_lines = [self._parse_notion_statement_line(r) for r in notion_rows]
        computed_totals = compute_statement_line_totals(parsed_notion_lines)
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
            "statement_page_id": summary.statement_page_id,
            "lines_total": summary.statement_lines_total,
            "matched": summary.matched,
            "ambiguous": summary.ambiguous,
            "unmatched": summary.unmatched,
            "candidates_created": len(created_candidates),
            "billing_summary": billing_summary,
            "computed_totals": computed_totals,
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
            total_due = billing_summary.get("total_due")
            due_date = billing_summary.get("due_date")
            if total_due is not None:
                due_line = f"• 本期應繳總額：NT${round(float(total_due)):,}" + (f"（截止 {due_date}）" if due_date else "")
            else:
                due_line = f"• 明細淨額合計：NT${round(float(computed_totals['net_lines_total'])):,}"
            header = (
                f"💳 {src['label']} {period} 自動對帳完成\n"
                f"{due_line}\n"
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

    # ------------------------------------------------------------------
    # Credit Card Statement Line Review & Reconciliation Actions
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_notion_statement_line(row: dict[str, Any]) -> dict[str, Any]:
        props = row.get("properties") or {}
        desc = _rt_plain(props.get("消費明細") or {}) or _title_plain(props.get("Name") or {})
        trans_d = _notion_date(props.get("消費日") or {})
        post_d = _notion_date(props.get("入帳起息日") or {})
        twd = _notion_number(props.get("新臺幣金額") or {})
        cur = (_select_name(props.get("幣別") or {}) or "TWD").upper()
        foreign_amt = _notion_number(props.get("外幣金額") or {})
        pay = _select_name(props.get("付款方式") or {}) or ""
        is_fee = bool((props.get("是否手續費") or {}).get("checkbox") is True)
        status = _select_name(props.get("對帳狀態") or {}) or "unmatched"
        linked_ids = [
            str(x.get("id"))
            for x in ((props.get("對應帳目") or {}).get("relation") or [])
            if isinstance(x, dict) and x.get("id")
        ]
        stmt_rels = [
            str(x.get("id"))
            for x in ((props.get("所屬帳單") or {}).get("relation") or [])
            if isinstance(x, dict) and x.get("id")
        ]
        return {
            "page_id": str(row.get("id") or ""),
            "statement_page_id": stmt_rels[0] if stmt_rels else "",
            "date": trans_d.isoformat() if trans_d else (post_d.isoformat() if post_d else ""),
            "post_date": post_d.isoformat() if post_d else "",
            "description": desc,
            "twd_amount": float(twd) if twd is not None else 0.0,
            "currency": cur,
            "foreign_amount": float(foreign_amt) if foreign_amt is not None else None,
            "payment_method": pay,
            "is_fee": is_fee,
            "status": status,
            "linked_ledger_ids": linked_ids,
        }

    def _get_run_by_statement_id(self, statement_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM statement_runs WHERE statement_id = ? ORDER BY ran_at DESC LIMIT 1",
                (statement_id,),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["summary"] = json.loads(d.get("summary_json") or "{}")
        except Exception:
            d["summary"] = {}
        return d

    def _update_run_snapshot(
        self,
        statement_id: str,
        *,
        lines_total: int | None = None,
        matched: int | None = None,
        ambiguous: int | None = None,
        unmatched: int | None = None,
        billing_summary: dict[str, Any] | None = None,
        computed_totals: dict[str, Any] | None = None,
    ) -> None:
        run = self._get_run_by_statement_id(statement_id)
        if not run:
            return
        summary = dict(run.get("summary") or {})
        if billing_summary:
            summary["billing_summary"] = billing_summary
        if computed_totals is not None:
            summary["computed_totals"] = computed_totals
        lt = run["lines_total"] if lines_total is None else int(lines_total)
        mt = run["matched"] if matched is None else int(matched)
        am = run["ambiguous"] if ambiguous is None else int(ambiguous)
        um = run["unmatched"] if unmatched is None else int(unmatched)
        summary.update({"lines_total": lt, "matched": mt, "ambiguous": am, "unmatched": um})
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE statement_runs
                SET lines_total = ?, matched = ?, ambiguous = ?, unmatched = ?, summary_json = ?
                WHERE id = ?
                """,
                (lt, mt, am, um, json.dumps(summary, ensure_ascii=False), int(run["id"])),
            )

    def _refresh_run_counts_from_notion(self, statement_id: str) -> dict[str, int]:
        rows = _fetch_statement_lines(statement_id)
        parsed = [self._parse_notion_statement_line(r) for r in rows]
        counts = self._count_line_statuses(parsed)
        self._update_run_snapshot(
            statement_id,
            lines_total=counts["lines_total"],
            matched=counts["matched"],
            ambiguous=counts["ambiguous"],
            unmatched=counts["unmatched"],
            computed_totals=compute_statement_line_totals(parsed),
        )
        return counts

    @staticmethod
    def _count_line_statuses(lines: list[dict[str, Any]]) -> dict[str, int]:
        matched = 0
        ambiguous = 0
        unmatched = 0
        ignored = 0
        for ln in lines:
            st = str(ln.get("status") or "")
            if st == "matched":
                matched += 1
            elif st == "unmatched":
                unmatched += 1
            elif st in ("ignored", ""):
                ignored += 1
            else:
                ambiguous += 1
        return {
            "lines_total": len(lines),
            "matched": matched,
            "ambiguous": ambiguous,
            "unmatched": unmatched,
            "ignored": ignored,
        }

    def _resolve_linked_ledgers(self, ledger_ids: list[str]) -> list[dict[str, Any]]:
        if not ledger_ids:
            return []
        ph = ",".join("?" for _ in ledger_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT page_id, transaction_id, date, item, currency, original_amount, twd_amount, payment_method, category
                FROM transactions
                WHERE page_id IN ({ph})
                """,
                ledger_ids,
            ).fetchall()
        by_id = {str(r["page_id"]): dict(r) for r in rows}
        return [by_id[lid] for lid in ledger_ids if lid in by_id]

    def _find_suggested_ledgers(
        self,
        *,
        date_str: str,
        twd_amount: float,
        currency: str,
        foreign_amount: float | None,
        payment_method: str,
        bank_methods: list[str],
        consumed_ledger_ids: set[str],
    ) -> list[dict[str, Any]]:
        """Query local SQLite ledger cache for single or batch matches around ±3 days."""
        if not date_str:
            return []
        try:
            dt = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
        except Exception:
            return []
        d_start = (dt - timedelta(days=3)).isoformat()
        d_end = (dt + timedelta(days=3)).isoformat()

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT page_id, transaction_id, batch_id, date, item, currency, original_amount,
                       twd_amount, payment_method, category, tx_type, detail
                FROM transactions
                WHERE archived = 0 AND date BETWEEN ? AND ?
                ORDER BY date ASC, page_id ASC
                """,
                (d_start, d_end),
            ).fetchall()

        allowed_methods = {m for m in ([payment_method] + list(bank_methods or [])) if m}
        suggestions: list[tuple[int, int, dict[str, Any]]] = []
        batch_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        abs_twd = abs(float(twd_amount))

        # Avoid duplicate `local:<tx_id>` placeholder rows when a real Notion page_id exists for that tx_id
        real_tx_ids = {
            str(r["transaction_id"])
            for r in rows
            if r["transaction_id"] and not str(r["page_id"]).startswith("local:")
        }

        for r in rows:
            rd = dict(r)
            pid = str(rd["page_id"])
            if pid in consumed_ledger_ids:
                continue
            if pid.startswith("local:") and str(rd.get("transaction_id") or "") in real_tx_ids:
                continue
            r_pay = str(rd.get("payment_method") or "")
            r_cur = str(rd.get("currency") or "TWD").upper()
            r_orig = float(rd.get("original_amount") or 0.0)
            r_twd = float(rd.get("twd_amount") or r_orig)
            same_card = (r_pay == payment_method) if payment_method else False
            same_bank = r_pay in allowed_methods if allowed_methods else False

            if rd.get("batch_id") and (same_card or same_bank):
                batch_buckets[str(rd["batch_id"])].append(rd)

            try:
                day_diff = abs((datetime.strptime(str(rd["date"])[:10], "%Y-%m-%d").date() - dt).days)
            except Exception:
                day_diff = 3

            exact_foreign = (
                currency != "TWD"
                and foreign_amount is not None
                and r_cur == currency
                and abs(abs(r_orig) - abs(float(foreign_amount))) <= (1.0 if currency == "JPY" else 0.1)
            )
            exact_twd = (
                r_cur == "TWD"
                and (round(r_orig, 2) == round(twd_amount, 2) or (twd_amount < 0 and round(abs(r_orig), 2) == round(abs_twd, 2)))
            )
            close_twd = abs(abs(r_twd) - abs_twd) <= max(5.0, abs_twd * 0.03)

            score: int | None = None
            reason = ""
            if (exact_foreign or exact_twd) and (same_card or same_bank) and day_diff <= 2:
                score = 0
                reason = "金額與日期相符"
            elif (exact_foreign or exact_twd) and (same_card or same_bank):
                score = 1
                reason = "金額相符（日期差 3 天）"
            elif close_twd and (same_card or same_bank) and day_diff <= 2:
                score = 2
                reason = "金額相近（同卡）"
            elif (exact_foreign or exact_twd) and day_diff <= 2:
                score = 3
                reason = f"金額相符（不同付款方式：{r_pay}）"
            elif same_card and day_diff <= 1:
                score = 4
                reason = "同日同卡紀錄"

            if score is not None:
                suggestions.append(
                    (
                        score,
                        day_diff,
                        {
                            "is_batch": False,
                            "ledger_page_ids": [pid],
                            "date": rd["date"],
                            "item": rd["item"],
                            "currency": r_cur,
                            "original_amount": r_orig,
                            "twd_amount": r_twd,
                            "payment_method": r_pay,
                            "category": rd["category"],
                            "tx_type": rd["tx_type"],
                            "match_reason": reason,
                        },
                    )
                )

        # Also check multi-entry batch sums (e.g. split receipts sharing a batch_id)
        for bid, grp in batch_buckets.items():
            if len(grp) < 2:
                continue
            sum_orig = sum(float(x.get("original_amount") or 0.0) for x in grp)
            sum_twd = sum(float(x.get("twd_amount") or 0.0) for x in grp)
            same_cur_all = len({str(x.get("currency") or "TWD").upper() for x in grp}) == 1
            grp_cur = str(grp[0].get("currency") or "TWD").upper() if same_cur_all else "TWD"
            match_twd = grp_cur == "TWD" and round(sum_orig, 2) == round(twd_amount, 2)
            match_fx = (
                currency != "TWD"
                and foreign_amount is not None
                and grp_cur == currency
                and abs(abs(sum_orig) - abs(float(foreign_amount))) <= (1.0 if currency == "JPY" else 0.1)
            )
            if match_twd or match_fx:
                names = " + ".join(str(x.get("item") or "") for x in grp[:4])
                if len(grp) > 4:
                    names += f" 等{len(grp)}筆"
                suggestions.append(
                    (
                        0,
                        0,
                        {
                            "is_batch": True,
                            "batch_id": bid,
                            "ledger_page_ids": [str(x["page_id"]) for x in grp],
                            "date": grp[0]["date"],
                            "item": f"批次拆帳 ({len(grp)}筆)：{names}",
                            "currency": grp_cur,
                            "original_amount": round(sum_orig, 2),
                            "twd_amount": round(sum_twd, 2),
                            "payment_method": grp[0]["payment_method"],
                            "category": grp[0]["category"],
                            "tx_type": grp[0]["tx_type"],
                            "match_reason": "批次合計金額相符",
                        },
                    )
                )

        suggestions.sort(key=lambda t: (t[0], t[1]))
        return [item for _, _, item in suggestions[:6]]

    def _find_matching_pending_candidate(
        self,
        *,
        date_str: str,
        twd_amount: float,
        currency: str,
        foreign_amount: float | None,
    ) -> dict[str, Any] | None:
        if not date_str:
            return None
        try:
            dt = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
        except Exception:
            return None
        d_start = (dt - timedelta(days=2)).isoformat()
        d_end = (dt + timedelta(days=2)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM gmail_candidates
                WHERE status = 'pending' AND date BETWEEN ? AND ?
                ORDER BY CASE WHEN source_kind = 'statement_pdf' THEN 0 ELSE 1 END, id DESC
                """,
                (d_start, d_end),
            ).fetchall()
        for r in rows:
            d = dict(r)
            c_cur = str(d.get("currency") or "TWD").upper()
            c_orig = float(d.get("original_amount") or 0.0)
            c_twd = float(d.get("twd_estimate") or c_orig)
            if currency != "TWD" and foreign_amount is not None and c_cur == currency:
                if abs(abs(c_orig) - abs(float(foreign_amount))) <= 0.5:
                    return d
            if abs(abs(c_twd) - abs(float(twd_amount))) <= 2.0:
                return d
        return None

    def get_statement_details(
        self,
        *,
        statement_id: str,
        fetch_billing_if_missing: bool = False,
        source_id: str | None = None,
        message_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch live statement lines from Notion with totals, invoice enrichment & match suggestions."""
        run = self._get_run_by_statement_id(statement_id)
        summary = dict((run or {}).get("summary") or {})
        billing_summary = normalize_billing_summary(summary.get("billing_summary"))

        bank = str((run or {}).get("bank") or "")
        period = str((run or {}).get("period") or "")
        filename = str((run or {}).get("filename") or "")
        eff_source_id = source_id or str((run or {}).get("source_id") or "")
        eff_message_id = message_id or str((run or {}).get("message_id") or "")

        if not bank and "-" in statement_id:
            prefix = statement_id.split("-", 1)[0]
            cfg_guess = get_bank_config(prefix)
            if cfg_guess:
                bank = _normalize_bank_name(cfg_guess.bank_key)
        cfg = get_bank_config(bank) if bank else None
        bank_methods = list(cfg.payment_methods_default) if cfg else []

        # Optional lightweight billing summary extraction for older runs that lack total_due
        billing_warning = ""
        if fetch_billing_if_missing and billing_summary.get("total_due") is None and eff_source_id and eff_message_id:
            try:
                src = self._get_source(eff_source_id)
                msg = _gws_json(
                    [
                        "gmail",
                        "users",
                        "messages",
                        "get",
                        "--params",
                        json.dumps({"userId": "me", "id": eff_message_id, "format": "full"}),
                    ]
                )
                att = pick_best_pdf_attachment(
                    find_pdf_attachments(msg.get("payload") or {}),
                    str(src.get("filename_pattern") or ""),
                )
                if att:
                    pdf_bytes = self._download_attachment_bytes(eff_message_id, att["attachment_id"])
                    passwords = candidate_passwords_for_source(eff_source_id, password_path=self.password_path)
                    dec = decrypt_pdf_bytes(pdf_bytes, passwords)
                    if dec["status"] in ("unlocked", "not_encrypted") and dec["text"].strip():
                        billing_summary = self._extract_cc_billing_summary_from_text(
                            bank=bank or str(src.get("bank") or ""),
                            pdf_text=dec["text"],
                        )
            except Exception as exc:
                logger.warning("Backfill billing summary failed for %s: %s", statement_id, exc)
                billing_warning = str(exc)

        notion_rows = _fetch_statement_lines(statement_id)
        parsed_lines = [self._parse_notion_statement_line(r) for r in notion_rows]
        computed_totals = compute_statement_line_totals(parsed_lines)
        counts = self._count_line_statuses(parsed_lines)

        # Authoritatively sync the statement's date window from Notion so items deleted/archived
        # in Notion are pruned from local SQLite before suggesting ledger matches.
        valid_dates: list[datetime] = []
        for ln in parsed_lines:
            d_s = str(ln.get("date") or "")[:10]
            if len(d_s) == 10:
                try:
                    valid_dates.append(datetime.strptime(d_s, "%Y-%m-%d"))
                except Exception:
                    pass
        if valid_dates:
            win_start = (min(valid_dates) - timedelta(days=4)).strftime("%Y-%m-%d")
            win_end = (max(valid_dates) + timedelta(days=4)).strftime("%Y-%m-%d")
            try:
                self.ledger.sync_date_range_from_notion(start_date=win_start, end_date=win_end)
            except Exception as exc:
                logger.warning("Date-range Notion sync for %s (%s~%s) failed: %s", statement_id, win_start, win_end, exc)

        statement_page_id = str(summary.get("statement_page_id") or "")
        if not statement_page_id:
            for ln in parsed_lines:
                if ln.get("statement_page_id"):
                    statement_page_id = str(ln["statement_page_id"])
                    break

        # Collect already-linked ledger IDs on matched lines so suggestions avoid already-matched entries
        consumed_ledger_ids: set[str] = set()
        for ln in parsed_lines:
            if ln["status"] == "matched":
                consumed_ledger_ids.update(ln["linked_ledger_ids"])

        # Best-effort invoice pool lookup for non-matched rows
        inv_pool = None
        format_brief_fn = None
        try:
            from app.services.invoice_importer import InvoiceImporter, format_invoice_items_brief

            inv_pool = InvoiceImporter(db_path=self.ledger.db_path)
            format_brief_fn = format_invoice_items_brief
        except Exception:
            pass

        enriched_lines: list[dict[str, Any]] = []
        for ln in parsed_lines:
            item_out = dict(ln)
            item_out["linked_ledgers"] = self._resolve_linked_ledgers(ln["linked_ledger_ids"])
            item_out["suggested_ledgers"] = []
            item_out["invoice_brief"] = ""
            item_out["candidate_id"] = None
            item_out["suggested_item"] = ln["description"][:40]
            item_out["suggested_category"] = "家庭/雜項"
            item_out["suggested_necessity"] = "必要日常支出"
            item_out["suggested_tx_type"] = "支出"
            if ln["twd_amount"] < 0 and _is_cashback_or_rebate_desc(ln["description"]):
                item_out["suggested_tx_type"] = "收入"
                item_out["suggested_category"] = "收入/回饋金"
                item_out["suggested_necessity"] = "N/A"
            if not item_out["payment_method"] and bank_methods:
                item_out["payment_method"] = bank_methods[0]

            if ln["status"] in ("proposed", "unmatched"):
                item_out["suggested_ledgers"] = self._find_suggested_ledgers(
                    date_str=ln["date"],
                    twd_amount=ln["twd_amount"],
                    currency=ln["currency"],
                    foreign_amount=ln["foreign_amount"],
                    payment_method=item_out["payment_method"],
                    bank_methods=bank_methods,
                    consumed_ledger_ids=consumed_ledger_ids,
                )
                if inv_pool and format_brief_fn and ln["date"] and ln["twd_amount"] > 0:
                    try:
                        hits = inv_pool.lookup_for_transaction(
                            date_str=ln["date"],
                            twd_amount=ln["twd_amount"],
                            currency=ln["currency"],
                            original_amount=ln["foreign_amount"],
                        )
                        if hits:
                            item_out["invoice_brief"] = format_brief_fn(hits[0])
                    except Exception:
                        pass
                cand = self._find_matching_pending_candidate(
                    date_str=ln["date"],
                    twd_amount=ln["twd_amount"],
                    currency=ln["currency"],
                    foreign_amount=ln["foreign_amount"],
                )
                if cand:
                    item_out["candidate_id"] = cand["id"]
                    item_out["suggested_item"] = cand.get("item") or item_out["suggested_item"]
                    item_out["suggested_category"] = cand.get("category") or item_out["suggested_category"]
                    item_out["suggested_necessity"] = cand.get("necessity") or item_out["suggested_necessity"]

            cat_fallback = "收入/回饋金" if item_out["suggested_tx_type"] == "收入" else "家庭/雜項"
            item_out["suggested_category"] = resolve_category_autocorrect(
                str(item_out.get("suggested_category") or cat_fallback),
                fallback=cat_fallback,
                context_text=str(item_out.get("suggested_item") or ln["description"]),
            )
            enriched_lines.append(item_out)

        # Sort so actionable items (proposed, unmatched) appear cleanly by date
        status_order = {"proposed": 0, "unmatched": 1, "matched": 2, "ignored": 3}
        enriched_lines.sort(key=lambda x: (status_order.get(x["status"], 9), x.get("date") or "", x.get("description") or ""))

        if run:
            self._update_run_snapshot(
                statement_id,
                lines_total=counts["lines_total"],
                matched=counts["matched"],
                ambiguous=counts["ambiguous"],
                unmatched=counts["unmatched"],
                billing_summary=billing_summary or None,
                computed_totals=computed_totals,
            )
        elif parsed_lines or billing_summary:
            cache_mid = eff_message_id or f"notion:{statement_id}"
            eff_period_save = period or _extract_period_from_statement_ref(statement_id)
            self._save_run(
                message_id=cache_mid,
                source_id=eff_source_id,
                bank=bank,
                kind="credit_card",
                period=eff_period_save,
                filename=filename,
                statement_id=statement_id,
                status="ok",
                lines_total=counts["lines_total"],
                matched=counts["matched"],
                ambiguous=counts["ambiguous"],
                unmatched=counts["unmatched"],
                candidates_created=0,
                summary={
                    "statement_id": statement_id,
                    "statement_page_id": statement_page_id,
                    "billing_summary": billing_summary,
                    "computed_totals": computed_totals,
                },
            )

        # Determine default card account for paying this statement
        default_target_card = bank_methods[0] if bank_methods else ""
        if not default_target_card:
            for ln in parsed_lines:
                if ln.get("payment_method"):
                    default_target_card = str(ln["payment_method"])
                    break

        bill_payment = summary.get("bill_payment") if isinstance(summary.get("bill_payment"), dict) else None
        if not bill_payment:
            bill_payment = self._detect_existing_bill_payment(
                bank=bank,
                period=period or _extract_period_from_statement_ref(statement_id),
                bank_methods=bank_methods,
                expected_amount=billing_summary.get("total_due")
                if billing_summary.get("total_due") is not None
                else computed_totals.get("net_lines_total"),
            )

        return {
            "status": "ok",
            "statement_id": statement_id,
            "statement_page_id": statement_page_id,
            "source_id": eff_source_id,
            "message_id": eff_message_id,
            "bank": bank,
            "period": period,
            "filename": filename,
            "run_status": str((run or {}).get("status") or ""),
            "manual_completed": bool((run or {}).get("status") == "completed" or summary.get("manual_completed")),
            "default_target_card": default_target_card,
            "bank_methods": bank_methods,
            "bill_payment": bill_payment,
            "counts": counts,
            "billing_summary": billing_summary,
            "computed_totals": computed_totals,
            "billing_warning": billing_warning,
            "lines": enriched_lines,
        }

    def _detect_existing_bill_payment(
        self,
        *,
        bank: str,
        period: str,
        bank_methods: list[str],
        expected_amount: float | None,
    ) -> dict[str, Any] | None:
        """Best-effort check whether this statement's bill payment is already in local ledger."""
        if not period or expected_amount is None or float(expected_amount) <= 0:
            return None
        try:
            start_dt = datetime.strptime(f"{period[:7]}-01", "%Y-%m-%d").date()
            end_dt = start_dt + timedelta(days=75)
        except Exception:
            return None
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT date, batch_id, transaction_id, item, original_amount, payment_method, tx_type
                FROM transactions
                WHERE archived = 0
                  AND category = '系統/繳卡費'
                  AND date BETWEEN ? AND ?
                ORDER BY date DESC, transaction_id DESC
                """,
                (start_dt.isoformat(), end_dt.isoformat()),
            ).fetchall()
        exp = float(expected_amount)
        card_set = {m for m in bank_methods if m}
        by_batch: dict[str, list[dict[str, Any]]] = defaultdict(list)
        singles: list[dict[str, Any]] = []
        for r in rows:
            rd = dict(r)
            if rd.get("batch_id"):
                by_batch[str(rd["batch_id"])].append(rd)
            else:
                singles.append(rd)

        for bid, grp in by_batch.items():
            amt = abs(float(grp[0].get("original_amount") or 0.0))
            if abs(amt - exp) > 5.0:
                continue
            pays = {str(x.get("payment_method") or "") for x in grp}
            item_s = str(grp[0].get("item") or "")
            if (card_set and (pays & card_set)) or (bank and bank in item_s):
                payer = next((str(x["payment_method"]) for x in grp if x.get("tx_type") == "轉帳"), "")
                target = next((str(x["payment_method"]) for x in grp if x.get("tx_type") == "收入"), "")
                return {
                    "date": grp[0]["date"],
                    "amount": amt,
                    "payer_account": payer,
                    "target_card": target,
                    "item": item_s,
                    "source": "ledger",
                }
        for rd in singles:
            amt = abs(float(rd.get("original_amount") or 0.0))
            if abs(amt - exp) > 5.0:
                continue
            item_s = str(rd.get("item") or "")
            if bank and bank in item_s:
                return {
                    "date": rd["date"],
                    "amount": amt,
                    "payer_account": str(rd.get("payment_method") or ""),
                    "target_card": bank_methods[0] if bank_methods else "",
                    "item": item_s,
                    "source": "ledger",
                }
        return None

    def book_statement_payment(
        self,
        *,
        statement_id: str,
        amount: float,
        payer_account: str = "合庫",
        target_card: str | None = None,
        date_str: str | None = None,
        bank: str | None = None,
        period: str | None = None,
        user_id: str = DEFAULT_TELEGRAM_CHAT_ID,
    ) -> dict[str, Any]:
        """Book a dual-entry credit card bill payment (轉帳 from payer + 收入 to credit card)."""
        try:
            amt = round(float(amount), 2)
        except Exception:
            return {"status": "error", "message": "繳款金額格式不正確"}
        if amt <= 0:
            return {"status": "error", "message": "繳款金額必須大於 0"}

        run = self._get_run_by_statement_id(statement_id)
        eff_bank = (bank or "").strip() or str((run or {}).get("bank") or "")
        eff_period = (period or "").strip() or str((run or {}).get("period") or "") or _extract_period_from_statement_ref(statement_id)
        if not eff_bank and "-" in statement_id:
            cfg_guess = get_bank_config(statement_id.split("-", 1)[0])
            if cfg_guess:
                eff_bank = _normalize_bank_name(cfg_guess.bank_key)
        eff_bank_norm = _normalize_bank_name(eff_bank) if eff_bank else ""
        cfg = get_bank_config(eff_bank_norm) if eff_bank_norm else None

        eff_payer = (payer_account or "").strip() or "合庫"
        eff_target = (target_card or "").strip() or (cfg.payment_methods_default[0] if cfg and cfg.payment_methods_default else "")
        if not eff_target:
            return {"status": "error", "message": "請選擇要入帳的信用卡別"}
        eff_date = (date_str or "").strip()[:10] or datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d")

        bank_label = eff_bank_norm or eff_target
        item_name = f"{eff_payer}繳{bank_label}信用卡費"
        detail_str = f"{eff_payer}繳{eff_target} {eff_period} 信用卡帳單".strip()

        payload = {
            "entries": [
                {
                    "日期": eff_date,
                    "品項": item_name,
                    "原幣別": "TWD",
                    "原幣金額": amt,
                    "匯率": 1.0,
                    "付款方式": eff_payer,
                    "分類": "系統/繳卡費",
                    "必要性": "N/A",
                    "專案": "日常",
                    "交易類型": "轉帳",
                    "明細說明": detail_str,
                },
                {
                    "日期": eff_date,
                    "品項": item_name,
                    "原幣別": "TWD",
                    "原幣金額": amt,
                    "匯率": 1.0,
                    "付款方式": eff_target,
                    "分類": "系統/繳卡費",
                    "必要性": "N/A",
                    "專案": "日常",
                    "交易類型": "收入",
                    "明細說明": detail_str,
                },
            ]
        }
        try:
            entries = _build_entries_for_ingest(payload, user_id=user_id)
        except Exception as exc:
            return {"status": "error", "message": f"驗證失敗：{exc}"}

        _, failure = send_multiple_webhooks(entries, user_id=user_id)
        if failure != 0:
            return {"status": "error", "message": "❌ 寫入 Notion 繳卡費紀錄失敗"}

        tx_ids = [e.交易ID for e in entries if e.交易ID]
        if user_id and tx_ids:
            KVStore().set(_ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id), {"transaction_ids": tx_ids}, ttl=1800)
        _best_effort_sync_local_cache(entries)

        payment_record = {
            "date": eff_date,
            "amount": amt,
            "payer_account": eff_payer,
            "target_card": eff_target,
            "item": item_name,
            "transaction_ids": tx_ids,
            "source": "statement_ui",
        }
        if run:
            summary = dict(run.get("summary") or {})
            summary["bill_payment"] = payment_record
            with self._connect() as conn:
                conn.execute(
                    "UPDATE statement_runs SET summary_json = ? WHERE id = ?",
                    (json.dumps(summary, ensure_ascii=False), int(run["id"])),
                )

        return {
            "status": "ok",
            "bill_payment": payment_record,
            "transaction_ids": tx_ids,
            "message": f"✅ 已記繳卡費（雙分錄）｜{eff_payer} → {eff_target} NT${round(amt):,}（{eff_date}）",
        }

    def ignore_statement_line(
        self,
        *,
        line_page_id: str,
        statement_id: str | None = None,
        candidate_id: int | None = None,
    ) -> dict[str, Any]:
        _notion_patch_page(line_page_id, {"對帳狀態": {"select": {"name": "ignored"}}})
        if candidate_id:
            try:
                self.scanner.ignore_candidate(int(candidate_id))
            except Exception as exc:
                logger.warning("Failed ignoring linked candidate #%s: %s", candidate_id, exc)
        counts = self._refresh_run_counts_from_notion(statement_id) if statement_id else None
        return {
            "status": "ok",
            "line_page_id": line_page_id,
            "new_status": "ignored",
            "counts": counts,
            "message": "🗑️ 已標記為忽略",
        }

    def reopen_statement_line(
        self,
        *,
        line_page_id: str,
        statement_id: str | None = None,
    ) -> dict[str, Any]:
        _notion_patch_page(line_page_id, {"對帳狀態": {"select": {"name": "unmatched"}}})
        counts = self._refresh_run_counts_from_notion(statement_id) if statement_id else None
        return {
            "status": "ok",
            "line_page_id": line_page_id,
            "new_status": "unmatched",
            "counts": counts,
            "message": "↩️ 已恢復為未匹配",
        }

    def _resolve_real_notion_ledger_ids(self, ledger_page_ids: list[str]) -> list[str]:
        real_ids: list[str] = []
        local_tx_ids: list[str] = []
        for lid in ledger_page_ids:
            s = str(lid or "").strip()
            if not s:
                continue
            if s.startswith("local:"):
                local_tx_ids.append(s[6:])
            else:
                real_ids.append(s)
        if local_tx_ids:
            real_ids.extend(_fetch_ledger_page_ids_by_transaction_ids(local_tx_ids))
        return sorted(set(real_ids))

    def link_statement_line(
        self,
        *,
        line_page_id: str,
        ledger_page_ids: list[str],
        statement_id: str | None = None,
        statement_page_id: str | None = None,
        candidate_id: int | None = None,
    ) -> dict[str, Any]:
        resolved_ids = self._resolve_real_notion_ledger_ids(ledger_page_ids)
        if not resolved_ids:
            return {"status": "error", "message": "找不到可綁定的 Notion 帳目 ID"}
        # Guard against linking to pages that were deleted/archived in Notion
        active_ids: list[str] = []
        archived_ids: list[str] = []
        for lid in resolved_ids:
            try:
                page = _notion_get_page(lid)
                if page.get("archived") or page.get("in_trash"):
                    archived_ids.append(lid)
                else:
                    active_ids.append(lid)
            except Exception:
                active_ids.append(lid)
        if archived_ids:
            self.ledger.mark_archived_by_page_ids(archived_ids)
            return {
                "status": "error",
                "archived_ledger_ids": archived_ids,
                "message": "⚠️ 所選帳目在 Notion 已被刪除，已從可綁定清單移除，請重新選擇。",
            }
        resolved_ids = active_ids
        eff_stmt_page_id = str(statement_page_id or "").strip()
        if not eff_stmt_page_id:
            line_page = _notion_get_page(line_page_id)
            lprops = (line_page or {}).get("properties") or {}
            stmt_rel = [x.get("id") for x in ((lprops.get("所屬帳單") or {}).get("relation") or []) if x.get("id")]
            if stmt_rel:
                eff_stmt_page_id = str(stmt_rel[0])
        _link_statement_line_to_ledger(
            line_page_id=line_page_id,
            ledger_page_ids=resolved_ids,
            statement_page_id=eff_stmt_page_id,
        )
        if candidate_id:
            try:
                self.scanner.ignore_candidate(int(candidate_id))
            except Exception as exc:
                logger.warning("Failed resolving candidate #%s after link: %s", candidate_id, exc)
        counts = self._refresh_run_counts_from_notion(statement_id) if statement_id else None
        return {
            "status": "ok",
            "line_page_id": line_page_id,
            "new_status": "matched",
            "linked_ledger_ids": resolved_ids,
            "linked_ledgers": self._resolve_linked_ledgers(resolved_ids),
            "counts": counts,
            "message": f"🔗 已綁定 {len(resolved_ids)} 筆帳目並標為已匹配",
        }

    def book_statement_line(
        self,
        *,
        line_page_id: str,
        item: str,
        category: str,
        payment_method: str,
        necessity: str = "必要日常支出",
        project: str = "日常",
        tx_type: str | None = None,
        detail: str | None = None,
        statement_id: str | None = None,
        statement_page_id: str | None = None,
        candidate_id: int | None = None,
        user_id: str = DEFAULT_TELEGRAM_CHAT_ID,
    ) -> dict[str, Any]:
        line_page = _notion_get_page(line_page_id)
        parsed = self._parse_notion_statement_line(line_page)
        eff_stmt_page_id = str(statement_page_id or parsed.get("statement_page_id") or "").strip()
        eff_date = parsed.get("date") or datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d")
        twd = float(parsed.get("twd_amount") or 0.0)
        cur = str(parsed.get("currency") or "TWD").upper()
        fa = parsed.get("foreign_amount")

        eff_tx_type = (tx_type or "").strip() or ("收入" if (twd < 0 and _is_cashback_or_rebate_desc(parsed["description"])) else "支出")
        if cur != "TWD" and fa is not None and float(fa) != 0:
            orig_amt = abs(float(fa)) if eff_tx_type == "收入" else float(fa)
            fx_rate = round(abs(twd) / abs(float(fa)), 4)
        else:
            cur = "TWD"
            orig_amt = abs(twd) if eff_tx_type == "收入" else twd
            fx_rate = 1.0

        eff_necessity = (
            "N/A"
            if eff_tx_type in ("收入", "轉帳", "提款")
            else (necessity if is_allowed_necessity(necessity) else "必要日常支出")
        )
        eff_item = (item or "").strip() or parsed["description"][:40]
        eff_detail = (detail or "").strip() or f"帳單核對轉記帳：{parsed['description'][:80]}"
        eff_pay = (payment_method or "").strip() or parsed.get("payment_method") or "N/A"
        raw_cat = (category or "").strip()
        if raw_cat == "個人/其他":
            raw_cat = "收入/回饋金" if (eff_tx_type == "收入" and _is_cashback_or_rebate_desc(parsed["description"])) else (
                "收入/其他" if eff_tx_type == "收入" else "家庭/雜項"
            )
        eff_cat = raw_cat or ("收入/回饋金" if eff_tx_type == "收入" else "家庭/雜項")

        payload = {
            "entries": [
                {
                    "日期": eff_date,
                    "品項": eff_item,
                    "原幣別": cur,
                    "原幣金額": orig_amt,
                    "匯率": fx_rate,
                    "付款方式": eff_pay,
                    "分類": eff_cat,
                    "必要性": eff_necessity,
                    "專案": (project or "").strip() or "日常",
                    "交易類型": eff_tx_type,
                    "明細說明": eff_detail,
                }
            ]
        }
        try:
            entries = _build_entries_for_ingest(payload, user_id=user_id)
        except Exception as exc:
            return {"status": "error", "message": f"驗證失敗：{exc}"}

        if not send_to_webhook(entries[0], user_id=user_id):
            return {"status": "error", "message": "❌ 寫入 Notion 失敗"}

        tx_ids = [e.交易ID for e in entries if e.交易ID]
        if user_id and tx_ids:
            KVStore().set(_ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id), {"transaction_ids": tx_ids}, ttl=1800)
        _best_effort_sync_local_cache(entries)

        ledger_page_ids = _fetch_ledger_page_ids_by_transaction_ids(tx_ids)
        if ledger_page_ids:
            _link_statement_line_to_ledger(
                line_page_id=line_page_id,
                ledger_page_ids=ledger_page_ids,
                statement_page_id=eff_stmt_page_id,
            )
        else:
            _notion_patch_page(line_page_id, {"對帳狀態": {"select": {"name": "matched"}}})

        if candidate_id:
            try:
                now_iso = datetime.now(TAIPEI_TZ).isoformat()
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE gmail_candidates SET status = 'booked', payment_method = ?, resolved_at = ? WHERE id = ?",
                        (eff_pay, now_iso, int(candidate_id)),
                    )
            except Exception as exc:
                logger.warning("Failed marking candidate #%s booked: %s", candidate_id, exc)

        counts = self._refresh_run_counts_from_notion(statement_id) if statement_id else None
        e0 = entries[0]
        amt_s = f"{e0.原幣別} {e0.原幣金額:g}" if e0.原幣別 != "TWD" else f"NT${round(e0.原幣金額):,}"
        return {
            "status": "ok",
            "line_page_id": line_page_id,
            "new_status": "matched",
            "transaction_ids": tx_ids,
            "linked_ledger_ids": ledger_page_ids,
            "counts": counts,
            "message": f"✅ 已轉記帳並匹配｜{e0.品項} {amt_s}（{e0.付款方式} · {e0.分類}）",
        }

    def list_credit_card_history(
        self,
        *,
        period: str | None = None,
        bank: str | None = None,
    ) -> dict[str, Any]:
        """List all historical credit card statements across periods (Notion + local SQLite runs)."""
        with self._connect() as conn:
            run_rows = conn.execute(
                "SELECT * FROM statement_runs WHERE kind = 'credit_card' ORDER BY period DESC, ran_at DESC"
            ).fetchall()

        merged: dict[str, dict[str, Any]] = {}
        for r in run_rows:
            d = dict(r)
            sid = str(d.get("statement_id") or "").strip()
            if not sid:
                continue
            try:
                summ = json.loads(d.get("summary_json") or "{}")
            except Exception:
                summ = {}
            mid = str(d.get("message_id") or "")
            real_mid = "" if mid.startswith("notion:") else mid
            # Prefer real Gmail-linked run over synthetic notion: cache if both exist
            if sid in merged and merged[sid].get("message_id") and not real_mid:
                continue
            eff_period = str(d.get("period") or "") or _extract_period_from_statement_ref(sid)
            merged[sid] = {
                "statement_id": sid,
                "statement_page_id": str(summ.get("statement_page_id") or ""),
                "bank": str(d.get("bank") or ""),
                "period": eff_period,
                "title": f"{d.get('bank') or ''} {eff_period}".strip() or sid,
                "filename": str(d.get("filename") or ""),
                "source_id": str(d.get("source_id") or ""),
                "message_id": real_mid,
                "ran_at": str(d.get("ran_at") or ""),
                "imported_at": str(d.get("ran_at") or ""),
                "has_local_run": True,
                "run_status": str(d.get("status") or ""),
                "manual_completed": bool(d.get("status") == "completed" or summ.get("manual_completed")),
                "counts": {
                    "lines_total": int(d.get("lines_total") or 0),
                    "matched": int(d.get("matched") or 0),
                    "ambiguous": int(d.get("ambiguous") or 0),
                    "unmatched": int(d.get("unmatched") or 0),
                },
                "billing_summary": normalize_billing_summary(summ.get("billing_summary")),
                "computed_totals": summ.get("computed_totals") or {},
            }

        for row in list_existing_notion_statements():
            sid = str(row.get("statement_id") or "").strip()
            if not sid:
                continue
            eff_bank = str(row.get("bank") or "")
            eff_period = str(row.get("period") or "") or _extract_period_from_statement_ref(sid, row.get("title") or "")
            if sid in merged:
                if not merged[sid].get("statement_page_id") and row.get("page_id"):
                    merged[sid]["statement_page_id"] = row["page_id"]
                if not merged[sid].get("bank") and eff_bank:
                    merged[sid]["bank"] = eff_bank
                if not merged[sid].get("period") and eff_period:
                    merged[sid]["period"] = eff_period
                if row.get("title"):
                    merged[sid]["title"] = row["title"]
                if row.get("imported_at") and not merged[sid].get("imported_at"):
                    merged[sid]["imported_at"] = row["imported_at"]
            else:
                merged[sid] = {
                    "statement_id": sid,
                    "statement_page_id": str(row.get("page_id") or ""),
                    "bank": eff_bank,
                    "period": eff_period,
                    "title": str(row.get("title") or sid),
                    "filename": "",
                    "source_id": "",
                    "message_id": "",
                    "ran_at": "",
                    "imported_at": str(row.get("imported_at") or ""),
                    "has_local_run": False,
                    "run_status": "",
                    "manual_completed": False,
                    "counts": None,
                    "billing_summary": {},
                    "computed_totals": {},
                }

        all_items = list(merged.values())
        all_items.sort(
            key=lambda x: (x.get("period") or "", x.get("ran_at") or x.get("imported_at") or "", x.get("statement_id") or ""),
            reverse=True,
        )
        periods = sorted({x["period"] for x in all_items if x.get("period")}, reverse=True)
        banks = sorted({x["bank"] for x in all_items if x.get("bank")})

        p_filter = (period or "").strip()
        b_filter = (bank or "").strip()
        filtered = [
            x
            for x in all_items
            if (not p_filter or x.get("period") == p_filter)
            and (not b_filter or x.get("bank") == b_filter)
        ]

        return {
            "status": "ok",
            "statements": filtered,
            "periods": periods,
            "banks": banks,
            "total": len(filtered),
        }

    def rerun_reconcile(
        self,
        *,
        statement_id: str,
        bank: str | None = None,
        period: str | None = None,
        sync_ledger: bool = True,
    ) -> dict[str, Any]:
        """Re-run reconciliation on an existing Notion statement without duplicating lines."""
        run = self._get_run_by_statement_id(statement_id)
        eff_bank = (bank or "").strip() or str((run or {}).get("bank") or "")
        eff_period = (period or "").strip() or str((run or {}).get("period") or "") or _extract_period_from_statement_ref(statement_id)

        if not eff_bank and "-" in statement_id:
            prefix = statement_id.split("-", 1)[0]
            cfg_guess = get_bank_config(prefix)
            if cfg_guess:
                eff_bank = _normalize_bank_name(cfg_guess.bank_key)

        if not eff_bank or not eff_period:
            for nr in list_existing_notion_statements():
                if nr.get("statement_id") == statement_id:
                    eff_bank = eff_bank or str(nr.get("bank") or "")
                    eff_period = eff_period or str(nr.get("period") or "")
                    break

        eff_bank_norm = _normalize_bank_name(eff_bank) if eff_bank else ""
        cfg = get_bank_config(eff_bank_norm) if eff_bank_norm else None
        payment_methods = list(cfg.payment_methods_default) if cfg else []

        if not payment_methods:
            # Fallback: infer payment methods from existing lines on this statement
            existing_rows = _fetch_statement_lines(statement_id)
            inferred = sorted(
                {
                    self._parse_notion_statement_line(r)["payment_method"]
                    for r in existing_rows
                    if self._parse_notion_statement_line(r)["payment_method"]
                }
            )
            payment_methods = inferred

        if sync_ledger:
            try:
                self.ledger.sync_from_notion(full=False)
            except Exception as exc:
                logger.warning("Incremental Notion sync before rerun reconcile failed: %s", exc)

        reconcile_statement(
            statement_id=statement_id,
            period=eff_period or datetime.now(TAIPEI_TZ).strftime("%Y-%m"),
            payment_methods=payment_methods,
            bank=eff_bank_norm or "台新",
        )
        details = self.get_statement_details(statement_id=statement_id)
        c = details["counts"]
        details["rerun"] = True
        details["message"] = (
            f"🔁 重新配對完成！已匹配 {c['matched']}｜需確認 {c['ambiguous']}｜未匹配 {c['unmatched']}｜忽略 {c['ignored']}"
        )
        return details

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
