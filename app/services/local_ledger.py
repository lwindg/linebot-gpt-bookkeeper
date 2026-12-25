# -*- coding: utf-8 -*-
"""Local SQLite ledger cache synced from Notion for fast analytics & charts."""

from __future__ import annotations

import calendar
import logging
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

import requests
import yaml

from app.config import NOTION_DATABASE_ID, NOTION_TOKEN
from app.gpt.types import BookkeepingEntry
from app.shared.private_config import private_path, readable_path

logger = logging.getLogger(__name__)

NOTION_VERSION = "2022-06-28"
TAIPEI_TZ = ZoneInfo("Asia/Taipei")
EXPENSE_TX_TYPES = ("支出", "代墊", "需支付")
INCOME_TX_TYPES = ("收入",)
# Internal asset movements should never inflate expense or income totals,
# even when double-entry transfers emit an "收入" leg or a legacy row was tagged "支出".
CASHFLOW_EXCLUDED_CATEGORIES = ("系統/提款", "系統/轉帳", "系統/換匯", "系統/繳卡費")
# Money paid on behalf of others ("代墊") or already reimbursed ("已收款") is
# tracked in the receivable advance pool, not personal spending.
ADVANCE_EXCLUDED_STATUSES = ("代墊", "已收款")

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = _REPO_ROOT / "data" / "ledger.db"
REPORTING_CONFIG_PATH = private_path("reporting.yaml")

_FALLBACK_REPORTING_CONFIG: dict[str, Any] = {
    "default_scope": "personal",
    "scopes": {
        "personal": {"label": "個人財務", "exclude_accounts": [], "exclude_projects": []},
        "all": {"label": "全部帳戶"},
    },
}


def load_reporting_config() -> dict[str, Any]:
    path = readable_path("reporting.yaml")
    if not path.exists():
        return _FALLBACK_REPORTING_CONFIG
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        if isinstance(data, dict) and isinstance(data.get("scopes"), dict):
            return data
    except Exception as exc:
        logger.warning("Failed to load reporting.yaml: %s", exc)
    return _FALLBACK_REPORTING_CONFIG


def list_reporting_scopes() -> list[dict[str, str]]:
    cfg = load_reporting_config()
    scopes = cfg.get("scopes") or {}
    return [
        {"id": str(sid), "label": str((sc or {}).get("label") or sid)}
        for sid, sc in scopes.items()
    ]


def get_default_scope() -> str:
    cfg = load_reporting_config()
    return str(cfg.get("default_scope") or "personal")


def resolve_scope_filter(scope: str | None = None) -> tuple[str, list[Any], str, str]:
    """Return (sql_clause, params, scope_id, scope_label) for the requested reporting scope."""
    cfg = load_reporting_config()
    scopes = cfg.get("scopes") or {}
    default_id = str(cfg.get("default_scope") or "personal")
    scope_id = (scope or "").strip() or default_id
    if scope_id not in scopes:
        raise ValueError(f"unknown scope: {scope_id} (allowed: {', '.join(scopes.keys())})")

    sc = scopes.get(scope_id) or {}
    label = str(sc.get("label") or scope_id)

    clauses: list[str] = []
    params: list[Any] = []

    inc_accounts = [str(x).strip() for x in (sc.get("include_accounts") or []) if str(x).strip()]
    inc_projects = [str(x).strip() for x in (sc.get("include_projects") or []) if str(x).strip()]
    if inc_accounts or inc_projects:
        or_parts: list[str] = []
        if inc_accounts:
            ph = ",".join("?" for _ in inc_accounts)
            or_parts.append(f"COALESCE(payment_method, '') IN ({ph})")
            params.extend(inc_accounts)
        if inc_projects:
            ph = ",".join("?" for _ in inc_projects)
            or_parts.append(f"COALESCE(project, '') IN ({ph})")
            params.extend(inc_projects)
        clauses.append("(" + " OR ".join(or_parts) + ")")

    exc_accounts = [str(x).strip() for x in (sc.get("exclude_accounts") or []) if str(x).strip()]
    exc_projects = [str(x).strip() for x in (sc.get("exclude_projects") or []) if str(x).strip()]
    if exc_accounts:
        ph = ",".join("?" for _ in exc_accounts)
        clauses.append(f"COALESCE(payment_method, '') NOT IN ({ph})")
        params.extend(exc_accounts)
    if exc_projects:
        ph = ",".join("?" for _ in exc_projects)
        clauses.append(f"COALESCE(project, '') NOT IN ({ph})")
        params.extend(exc_projects)

    sql_clause = " AND ".join(clauses) if clauses else "1=1"
    return sql_clause, params, scope_id, label


def get_db_path(db_path: str | Path | None = None) -> Path:
    if db_path:
        return Path(db_path)
    env_path = os.getenv("BOOKKEEPER_SQLITE_PATH", "").strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_DB_PATH


def split_category_levels(category: str | None) -> tuple[str, str]:
    raw = (category or "").strip()
    if not raw:
        return "未分類", "未分類"
    parts = [p.strip() for p in raw.split("/") if p.strip()]
    if not parts:
        return "未分類", "未分類"
    l1 = parts[0]
    l2 = "/".join(parts[:2]) if len(parts) >= 2 else parts[0]
    return l1, l2


def _extract_batch_id(tx_id: str) -> str:
    if tx_id and "-" in tx_id and len(tx_id) >= 3 and tx_id[-3] == "-" and tx_id[-2:].isdigit():
        return tx_id.rsplit("-", 1)[0]
    return ""


def _prop_title(prop: dict[str, Any] | None) -> str:
    arr = (prop or {}).get("title") or []
    return "".join((x.get("plain_text") or (x.get("text") or {}).get("content") or "") for x in arr if isinstance(x, dict)).strip()


def _prop_rich_text(prop: dict[str, Any] | None) -> str:
    arr = (prop or {}).get("rich_text") or []
    return "".join((x.get("plain_text") or (x.get("text") or {}).get("content") or "") for x in arr if isinstance(x, dict)).strip()


def _prop_select(prop: dict[str, Any] | None) -> str:
    sel = (prop or {}).get("select")
    if isinstance(sel, dict):
        return str(sel.get("name") or "").strip()
    return ""


def _prop_number(prop: dict[str, Any] | None) -> Optional[float]:
    val = (prop or {}).get("number")
    if val is None:
        return None
    try:
        return float(val)
    except Exception:
        return None


def _prop_date(prop: dict[str, Any] | None) -> str:
    d = (prop or {}).get("date")
    if isinstance(d, dict):
        s = d.get("start")
        if isinstance(s, str) and len(s) >= 10:
            return s[:10]
    return ""


def _prop_formula_number(prop: dict[str, Any] | None) -> Optional[float]:
    f = (prop or {}).get("formula")
    if isinstance(f, dict) and f.get("type") == "number" and f.get("number") is not None:
        try:
            return float(f["number"])
        except Exception:
            return None
    return None


def parse_notion_page(page: dict[str, Any]) -> dict[str, Any]:
    """Convert a raw Notion ledger page into a flat dict for SQLite storage."""
    props = page.get("properties") or {}
    page_id = str(page.get("id") or "")
    date_str = _prop_date(props.get("日期"))
    year_month = date_str[:7] if len(date_str) >= 7 else ""

    item = _prop_title(props.get("品項"))
    currency = _prop_select(props.get("原幣別")) or "TWD"
    original_amount = _prop_number(props.get("原幣金額"))
    if original_amount is None:
        original_amount = 0.0
    fx_rate = _prop_number(props.get("匯率"))
    if fx_rate is None or fx_rate == 0:
        fx_rate = 1.0 if currency == "TWD" else 0.0
    fee = _prop_number(props.get("手續費")) or 0.0

    # Match Notion View v2.9 formula: round(amount * fx + fee)
    formula_twd = _prop_formula_number(props.get("台幣金額")) or _prop_formula_number(props.get("結算小計 (台幣)"))
    if formula_twd is not None:
        twd_amount = round(formula_twd)
    else:
        twd_amount = round(original_amount * fx_rate + fee)

    category = _prop_select(props.get("分類")) or "未分類"
    cat_l1, cat_l2 = split_category_levels(category)
    project = _prop_select(props.get("專案")) or "日常"
    payment_method = _prop_select(props.get("付款方式")) or "N/A"
    necessity = _prop_select(props.get("必要性")) or "N/A"
    tx_type = _prop_select(props.get("交易類型")) or "支出"
    advance_status = _prop_select(props.get("代墊狀態")) or "無"
    counterparty = _prop_rich_text(props.get("收款／支付對象")) or _prop_rich_text(props.get("收款支付對象"))
    tx_id = _prop_rich_text(props.get("交易ID"))
    batch_id = _prop_rich_text(props.get("批次ID")) or _extract_batch_id(tx_id)
    detail = _prop_rich_text(props.get("明細說明"))
    note = _prop_rich_text(props.get("附註"))

    return {
        "page_id": page_id,
        "transaction_id": tx_id,
        "batch_id": batch_id,
        "date": date_str,
        "year_month": year_month,
        "item": item,
        "currency": currency,
        "original_amount": original_amount,
        "fx_rate": fx_rate,
        "fee": fee,
        "twd_amount": float(twd_amount),
        "category": category,
        "category_l1": cat_l1,
        "category_l2": cat_l2,
        "project": project,
        "payment_method": payment_method,
        "necessity": necessity,
        "tx_type": tx_type,
        "advance_status": advance_status,
        "counterparty": counterparty,
        "detail": detail,
        "note": note,
        "last_edited_time": str(page.get("last_edited_time") or ""),
        "archived": 1 if (page.get("archived") or page.get("in_trash")) else 0,
    }


def _entry_to_row(entry: BookkeepingEntry) -> dict[str, Any]:
    date_str = str(entry.日期 or "")[:10]
    year_month = date_str[:7] if len(date_str) >= 7 else ""
    currency = entry.原幣別 or "TWD"
    amount = float(entry.原幣金額 or 0.0)
    fx = float(entry.匯率 or (1.0 if currency == "TWD" else 0.0))
    fee = float(getattr(entry, "手續費", 0.0) or 0.0)
    twd_amount = float(round(amount * fx + fee))
    category = entry.分類 or "未分類"
    cat_l1, cat_l2 = split_category_levels(category)
    tx_id = str(entry.交易ID or "").strip()
    now_iso = datetime.now(TAIPEI_TZ).isoformat()
    return {
        "page_id": f"local:{tx_id}" if tx_id else f"local:{now_iso}",
        "transaction_id": tx_id,
        "batch_id": _extract_batch_id(tx_id),
        "date": date_str,
        "year_month": year_month,
        "item": entry.品項 or "",
        "currency": currency,
        "original_amount": amount,
        "fx_rate": fx,
        "fee": fee,
        "twd_amount": twd_amount,
        "category": category,
        "category_l1": cat_l1,
        "category_l2": cat_l2,
        "project": entry.專案 or "日常",
        "payment_method": entry.付款方式 or "N/A",
        "necessity": entry.必要性 or "N/A",
        "tx_type": entry.交易類型 or "支出",
        "advance_status": entry.代墊狀態 or "無",
        "counterparty": entry.收款支付對象 or "",
        "detail": entry.明細說明 or "",
        "note": entry.附註 or "",
        "last_edited_time": now_iso,
        "archived": 0,
    }


class LocalLedger:
    def __init__(self, db_path: str | Path | None = None):
        self.db_path = get_db_path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS transactions (
                    page_id TEXT PRIMARY KEY,
                    transaction_id TEXT,
                    batch_id TEXT,
                    date TEXT,
                    year_month TEXT,
                    item TEXT,
                    currency TEXT,
                    original_amount REAL,
                    fx_rate REAL,
                    fee REAL,
                    twd_amount REAL,
                    category TEXT,
                    category_l1 TEXT,
                    category_l2 TEXT,
                    project TEXT,
                    payment_method TEXT,
                    necessity TEXT,
                    tx_type TEXT,
                    advance_status TEXT,
                    counterparty TEXT,
                    detail TEXT,
                    note TEXT,
                    last_edited_time TEXT,
                    archived INTEGER DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(date);
                CREATE INDEX IF NOT EXISTS idx_tx_ym ON transactions(year_month);
                CREATE INDEX IF NOT EXISTS idx_tx_type ON transactions(tx_type);
                CREATE INDEX IF NOT EXISTS idx_tx_cat_l1 ON transactions(category_l1);
                CREATE INDEX IF NOT EXISTS idx_tx_cat_l2 ON transactions(category_l2);
                CREATE INDEX IF NOT EXISTS idx_tx_payment ON transactions(payment_method);
                CREATE INDEX IF NOT EXISTS idx_tx_project ON transactions(project);
                CREATE INDEX IF NOT EXISTS idx_tx_txid ON transactions(transaction_id);

                CREATE TABLE IF NOT EXISTS sync_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                """
            )

    def get_meta(self, key: str) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM sync_meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO sync_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def upsert_rows(self, rows: Iterable[dict[str, Any]]) -> int:
        rows_list = list(rows)
        if not rows_list:
            return 0
        sql = """
            INSERT INTO transactions (
                page_id, transaction_id, batch_id, date, year_month, item,
                currency, original_amount, fx_rate, fee, twd_amount,
                category, category_l1, category_l2, project, payment_method,
                necessity, tx_type, advance_status, counterparty, detail, note,
                last_edited_time, archived
            ) VALUES (
                :page_id, :transaction_id, :batch_id, :date, :year_month, :item,
                :currency, :original_amount, :fx_rate, :fee, :twd_amount,
                :category, :category_l1, :category_l2, :project, :payment_method,
                :necessity, :tx_type, :advance_status, :counterparty, :detail, :note,
                :last_edited_time, :archived
            )
            ON CONFLICT(page_id) DO UPDATE SET
                transaction_id = excluded.transaction_id,
                batch_id = excluded.batch_id,
                date = excluded.date,
                year_month = excluded.year_month,
                item = excluded.item,
                currency = excluded.currency,
                original_amount = excluded.original_amount,
                fx_rate = excluded.fx_rate,
                fee = excluded.fee,
                twd_amount = excluded.twd_amount,
                category = excluded.category,
                category_l1 = excluded.category_l1,
                category_l2 = excluded.category_l2,
                project = excluded.project,
                payment_method = excluded.payment_method,
                necessity = excluded.necessity,
                tx_type = excluded.tx_type,
                advance_status = excluded.advance_status,
                counterparty = excluded.counterparty,
                detail = excluded.detail,
                note = excluded.note,
                last_edited_time = excluded.last_edited_time,
                archived = excluded.archived
        """
        with self._connect() as conn:
            # Remove local:* placeholders when canonical Notion rows arrive for the same transaction_id.
            notion_tx_ids = [
                r["transaction_id"]
                for r in rows_list
                if r.get("transaction_id") and not str(r.get("page_id", "")).startswith("local:")
            ]
            if notion_tx_ids:
                placeholders = ",".join("?" for _ in notion_tx_ids)
                conn.execute(
                    f"DELETE FROM transactions WHERE page_id LIKE 'local:%' AND transaction_id IN ({placeholders})",
                    notion_tx_ids,
                )
            conn.executemany(sql, rows_list)
        return len(rows_list)

    def delete_by_transaction_ids(self, transaction_ids: Iterable[str]) -> int:
        ids = [str(x).strip() for x in transaction_ids if str(x).strip()]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE transactions SET archived = 1 WHERE transaction_id IN ({placeholders})",
                ids,
            )
            return cur.rowcount

    def sync_from_notion(
        self,
        *,
        full: bool = False,
        token: str | None = None,
        database_id: str | None = None,
    ) -> dict[str, Any]:
        """Pull ledger rows from Notion DB into SQLite."""
        notion_token = token or NOTION_TOKEN
        notion_db = database_id or NOTION_DATABASE_ID
        if not notion_token or not notion_db:
            raise RuntimeError("NOTION_TOKEN or NOTION_DATABASE_ID is not configured")

        headers = {
            "Authorization": f"Bearer {notion_token}",
            "Content-Type": "application/json",
            "Notion-Version": NOTION_VERSION,
        }
        url = f"https://api.notion.com/v1/databases/{notion_db}/query"

        last_sync = self.get_meta("last_sync_at")
        is_full = full or not last_sync

        base_payload: dict[str, Any] = {"page_size": 100}
        if not is_full and last_sync:
            try:
                since_dt = datetime.fromisoformat(last_sync.replace("Z", "+00:00")) - timedelta(minutes=5)
                base_payload["filter"] = {
                    "timestamp": "last_edited_time",
                    "last_edited_time": {"on_or_after": since_dt.isoformat()},
                }
            except Exception:
                is_full = True

        pages: list[dict[str, Any]] = []
        cursor: Optional[str] = None
        while True:
            payload = dict(base_payload)
            if cursor:
                payload["start_cursor"] = cursor
            resp = requests.post(url, json=payload, headers=headers, timeout=30)
            if resp.status_code != 200:
                raise RuntimeError(f"Notion query failed ({resp.status_code}): {resp.text[:300]}")
            data = resp.json()
            pages.extend(data.get("results") or [])
            if not data.get("has_more"):
                break
            cursor = data.get("next_cursor")

        parsed_rows = [parse_notion_page(p) for p in pages]
        upserted = self.upsert_rows(parsed_rows)

        archived_removed = 0
        if is_full:
            active_page_ids = {r["page_id"] for r in parsed_rows if r.get("page_id")}
            with self._connect() as conn:
                existing_ids = {
                    str(r["page_id"])
                    for r in conn.execute("SELECT page_id FROM transactions WHERE archived = 0").fetchall()
                }
                stale = list(existing_ids - active_page_ids)
                if stale:
                    for i in range(0, len(stale), 500):
                        batch = stale[i : i + 500]
                        ph = ",".join("?" for _ in batch)
                        conn.execute(f"UPDATE transactions SET archived = 1 WHERE page_id IN ({ph})", batch)
                    archived_removed = len(stale)

        now_iso = datetime.now(TAIPEI_TZ).isoformat()
        self.set_meta("last_sync_at", now_iso)
        if is_full:
            self.set_meta("last_full_sync_at", now_iso)

        with self._connect() as conn:
            total_active = conn.execute("SELECT COUNT(*) AS c FROM transactions WHERE archived = 0").fetchone()["c"]

        return {
            "mode": "full" if is_full else "incremental",
            "fetched": len(pages),
            "upserted": upserted,
            "archived_removed": archived_removed,
            "total_active": int(total_active),
            "synced_at": now_iso,
            "db_path": str(self.db_path),
        }

    def mark_archived_by_page_ids(self, page_ids: list[str]) -> int:
        ids = [str(p).strip() for p in page_ids if str(p).strip()]
        if not ids:
            return 0
        ph = ",".join("?" for _ in ids)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE transactions SET archived = 1 WHERE page_id IN ({ph})",
                ids,
            )
            return int(cur.rowcount or 0)

    def sync_date_range_from_notion(
        self,
        *,
        start_date: str,
        end_date: str,
        token: str | None = None,
        database_id: str | None = None,
    ) -> dict[str, Any]:
        """Authoritatively sync a date window from Notion and archive rows deleted in Notion."""
        notion_token = token or NOTION_TOKEN
        notion_db = database_id or NOTION_DATABASE_ID
        if not notion_token or not notion_db:
            raise RuntimeError("NOTION_TOKEN or NOTION_DATABASE_ID is not configured")

        # Run a quick incremental sync first so rows whose date was moved out of this range
        # get updated to their new date instead of being falsely archived.
        if self.get_meta("last_sync_at"):
            try:
                self.sync_from_notion(full=False, token=notion_token, database_id=notion_db)
            except Exception as exc:
                logger.warning("Incremental sync before date-range sync failed: %s", exc)

        headers = {
            "Authorization": f"Bearer {notion_token}",
            "Content-Type": "application/json",
            "Notion-Version": NOTION_VERSION,
        }
        url = f"https://api.notion.com/v1/databases/{notion_db}/query"
        base_payload: dict[str, Any] = {
            "page_size": 100,
            "filter": {
                "and": [
                    {"property": "日期", "date": {"on_or_after": start_date}},
                    {"property": "日期", "date": {"on_or_before": end_date}},
                ]
            },
        }
        pages: list[dict[str, Any]] = []
        cursor: Optional[str] = None
        while True:
            payload = dict(base_payload)
            if cursor:
                payload["start_cursor"] = cursor
            resp = requests.post(url, json=payload, headers=headers, timeout=30)
            if resp.status_code != 200:
                raise RuntimeError(f"Notion date-range query failed ({resp.status_code}): {resp.text[:300]}")
            data = resp.json()
            pages.extend(data.get("results") or [])
            if not data.get("has_more"):
                break
            cursor = data.get("next_cursor")

        parsed_rows = [parse_notion_page(p) for p in pages]
        upserted = self.upsert_rows(parsed_rows)
        active_page_ids = {r["page_id"] for r in parsed_rows if r.get("page_id") and not r.get("archived")}

        archived_removed = 0
        with self._connect() as conn:
            existing_ids = {
                str(r["page_id"])
                for r in conn.execute(
                    "SELECT page_id FROM transactions WHERE archived = 0 AND date >= ? AND date <= ?",
                    (start_date, end_date),
                ).fetchall()
            }
            stale = list(existing_ids - active_page_ids)
            if stale:
                for i in range(0, len(stale), 500):
                    batch = stale[i : i + 500]
                    ph = ",".join("?" for _ in batch)
                    conn.execute(f"UPDATE transactions SET archived = 1 WHERE page_id IN ({ph})", batch)
                archived_removed = len(stale)

        return {
            "mode": "date_range",
            "start_date": start_date,
            "end_date": end_date,
            "fetched": len(pages),
            "upserted": upserted,
            "archived_removed": archived_removed,
        }

    # ------------------------------------------------------------------
    # Analytics queries
    # ------------------------------------------------------------------
    def _previous_month(self, year_month: str) -> str:
        y, m = int(year_month[:4]), int(year_month[5:7])
        if m == 1:
            return f"{y - 1:04d}-12"
        return f"{y:04d}-{m - 1:02d}"

    def _month_range(self, year_month: str) -> tuple[str, str, int]:
        y, m = int(year_month[:4]), int(year_month[5:7])
        last_day = calendar.monthrange(y, m)[1]
        today = datetime.now(TAIPEI_TZ).date()
        start = f"{y:04d}-{m:02d}-01"
        end = f"{y:04d}-{m:02d}-{last_day:02d}"
        if today.year == y and today.month == m:
            elapsed_days = max(1, today.day)
        else:
            elapsed_days = last_day
        return start, end, elapsed_days

    def get_period_summary(
        self,
        *,
        start_date: str,
        end_date: str,
        label: str | None = None,
        compare_start: str | None = None,
        compare_end: str | None = None,
        elapsed_days: int | None = None,
        scope: str | None = None,
    ) -> dict[str, Any]:
        exp_ph = ",".join("?" for _ in EXPENSE_TX_TYPES)
        inc_ph = ",".join("?" for _ in INCOME_TX_TYPES)
        cf_ph = ",".join("?" for _ in CASHFLOW_EXCLUDED_CATEGORIES)
        adv_ph = ",".join("?" for _ in ADVANCE_EXCLUDED_STATUSES)
        not_cf = f"COALESCE(category, '') NOT IN ({cf_ph})"
        not_adv = f"COALESCE(advance_status, '無') NOT IN ({adv_ph})"
        exp_cond = f"tx_type IN ({exp_ph}) AND {not_cf} AND {not_adv}"
        exp_params = (*EXPENSE_TX_TYPES, *CASHFLOW_EXCLUDED_CATEGORIES, *ADVANCE_EXCLUDED_STATUSES)
        scope_sql, scope_params, scope_id, scope_label = resolve_scope_filter(scope)

        with self._connect() as conn:
            totals_row = conn.execute(
                f"""
                SELECT
                    COALESCE(SUM(CASE WHEN {exp_cond} THEN twd_amount ELSE 0 END), 0) AS total_expense,
                    COALESCE(SUM(CASE WHEN tx_type IN ({inc_ph}) AND {not_cf} THEN twd_amount ELSE 0 END), 0) AS total_income,
                    SUM(CASE WHEN {exp_cond} THEN 1 ELSE 0 END) AS expense_count,
                    COUNT(*) AS total_count
                FROM transactions
                WHERE archived = 0 AND {scope_sql} AND date >= ? AND date <= ?
                """,
                (
                    *exp_params,
                    *INCOME_TX_TYPES,
                    *CASHFLOW_EXCLUDED_CATEGORIES,
                    *exp_params,
                    *scope_params,
                    start_date,
                    end_date,
                ),
            ).fetchone()

            total_expense = float(totals_row["total_expense"] or 0.0)
            total_income = float(totals_row["total_income"] or 0.0)
            expense_count = int(totals_row["expense_count"] or 0)
            total_count = int(totals_row["total_count"] or 0)

            if elapsed_days is None:
                d0 = datetime.strptime(start_date, "%Y-%m-%d").date()
                d1 = datetime.strptime(end_date, "%Y-%m-%d").date()
                today = datetime.now(TAIPEI_TZ).date()
                eff_end = min(d1, today) if d0 <= today else d1
                elapsed_days = max(1, (eff_end - d0).days + 1)

            daily_avg = round(total_expense / max(1, elapsed_days))

            prev_expense: Optional[float] = None
            mom_pct: Optional[float] = None
            if compare_start and compare_end:
                prev_row = conn.execute(
                    f"""
                    SELECT COALESCE(SUM(twd_amount), 0) AS prev_exp
                    FROM transactions
                    WHERE archived = 0 AND {scope_sql} AND {exp_cond} AND date >= ? AND date <= ?
                    """,
                    (*scope_params, *exp_params, compare_start, compare_end),
                ).fetchone()
                prev_expense = float(prev_row["prev_exp"] or 0.0)
                if prev_expense > 0:
                    mom_pct = round(((total_expense - prev_expense) / prev_expense) * 100.0, 1)

            def _group_by(col: str, limit: int = 20) -> list[dict[str, Any]]:
                rows = conn.execute(
                    f"""
                    SELECT COALESCE(NULLIF({col}, ''), '未分類') AS name,
                           SUM(twd_amount) AS amount,
                           COUNT(*) AS count
                    FROM transactions
                    WHERE archived = 0 AND {scope_sql} AND {exp_cond} AND date >= ? AND date <= ?
                    GROUP BY name
                    HAVING amount != 0
                    ORDER BY amount DESC
                    LIMIT ?
                    """,
                    (*scope_params, *exp_params, start_date, end_date, limit),
                ).fetchall()
                out = []
                for r in rows:
                    amt = float(r["amount"] or 0.0)
                    pct = round((amt / total_expense) * 100.0, 1) if total_expense > 0 else 0.0
                    out.append({"name": str(r["name"]), "amount": round(amt), "count": int(r["count"]), "pct": pct})
                return out

            by_category_l1 = _group_by("category_l1", limit=15)
            by_category_l2 = _group_by("category_l2", limit=15)
            by_necessity = _group_by("necessity", limit=10)
            by_payment = _group_by("payment_method", limit=12)
            by_project = _group_by("project", limit=12)

            top_expenses_rows = conn.execute(
                f"""
                SELECT date, item, category, payment_method, necessity, project, twd_amount
                FROM transactions
                WHERE archived = 0 AND {scope_sql} AND {exp_cond} AND date >= ? AND date <= ? AND twd_amount > 0
                ORDER BY twd_amount DESC, date DESC
                LIMIT 10
                """,
                (*scope_params, *exp_params, start_date, end_date),
            ).fetchall()
            top_expenses = [dict(r) for r in top_expenses_rows]

            daily_rows = conn.execute(
                f"""
                SELECT date, SUM(twd_amount) AS amount, COUNT(*) AS count
                FROM transactions
                WHERE archived = 0 AND {scope_sql} AND {exp_cond} AND date >= ? AND date <= ?
                GROUP BY date
                ORDER BY date ASC
                """,
                (*scope_params, *exp_params, start_date, end_date),
            ).fetchall()
            daily_series = [{"date": str(r["date"]), "amount": round(float(r["amount"] or 0)), "count": int(r["count"])} for r in daily_rows]

        return {
            "scope": scope_id,
            "scope_label": scope_label,
            "label": label or f"{start_date} ~ {end_date}",
            "start_date": start_date,
            "end_date": end_date,
            "elapsed_days": elapsed_days,
            "total_expense": round(total_expense),
            "total_income": round(total_income),
            "net": round(total_income - total_expense),
            "daily_avg": daily_avg,
            "expense_count": expense_count,
            "total_count": total_count,
            "prev_expense": round(prev_expense) if prev_expense is not None else None,
            "mom_pct": mom_pct,
            "by_category_l1": by_category_l1,
            "by_category_l2": by_category_l2,
            "by_necessity": by_necessity,
            "by_payment": by_payment,
            "by_project": by_project,
            "top_expenses": top_expenses,
            "daily_series": daily_series,
            "last_sync_at": self.get_meta("last_sync_at"),
        }

    def get_monthly_summary(self, year_month: str, *, scope: str | None = None) -> dict[str, Any]:
        start, end, elapsed = self._month_range(year_month)
        prev_ym = self._previous_month(year_month)
        p_start, p_end, _ = self._month_range(prev_ym)
        summary = self.get_period_summary(
            start_date=start,
            end_date=end,
            label=year_month,
            compare_start=p_start,
            compare_end=p_end,
            elapsed_days=elapsed,
            scope=scope,
        )
        summary["year_month"] = year_month
        summary["prev_month"] = prev_ym
        return summary

    def get_monthly_trend(self, *, end_month: str, months: int = 6, scope: str | None = None) -> list[dict[str, Any]]:
        y, m = int(end_month[:4]), int(end_month[5:7])
        ym_list: list[str] = []
        for i in range(months - 1, -1, -1):
            total_m = (y * 12 + (m - 1)) - i
            yy, mm = divmod(total_m, 12)
            ym_list.append(f"{yy:04d}-{mm + 1:02d}")

        exp_ph = ",".join("?" for _ in EXPENSE_TX_TYPES)
        inc_ph = ",".join("?" for _ in INCOME_TX_TYPES)
        cf_ph = ",".join("?" for _ in CASHFLOW_EXCLUDED_CATEGORIES)
        adv_ph = ",".join("?" for _ in ADVANCE_EXCLUDED_STATUSES)
        ym_ph = ",".join("?" for _ in ym_list)
        not_cf = f"COALESCE(category, '') NOT IN ({cf_ph})"
        not_adv = f"COALESCE(advance_status, '無') NOT IN ({adv_ph})"
        exp_cond = f"tx_type IN ({exp_ph}) AND {not_cf} AND {not_adv}"
        exp_params = (*EXPENSE_TX_TYPES, *CASHFLOW_EXCLUDED_CATEGORIES, *ADVANCE_EXCLUDED_STATUSES)
        scope_sql, scope_params, _scope_id, _scope_label = resolve_scope_filter(scope)

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT year_month,
                       COALESCE(SUM(CASE WHEN {exp_cond} THEN twd_amount ELSE 0 END), 0) AS expense,
                       COALESCE(SUM(CASE WHEN tx_type IN ({inc_ph}) AND {not_cf} THEN twd_amount ELSE 0 END), 0) AS income,
                       SUM(CASE WHEN {exp_cond} THEN 1 ELSE 0 END) AS count
                FROM transactions
                WHERE archived = 0 AND {scope_sql} AND year_month IN ({ym_ph})
                GROUP BY year_month
                """,
                (
                    *exp_params,
                    *INCOME_TX_TYPES,
                    *CASHFLOW_EXCLUDED_CATEGORIES,
                    *exp_params,
                    *scope_params,
                    *ym_list,
                ),
            ).fetchall()
        by_ym = {str(r["year_month"]): r for r in rows}

        out: list[dict[str, Any]] = []
        for ym in ym_list:
            r = by_ym.get(ym)
            exp = round(float(r["expense"] or 0)) if r else 0
            inc = round(float(r["income"] or 0)) if r else 0
            cnt = int(r["count"] or 0) if r else 0
            out.append({"year_month": ym, "expense": exp, "income": inc, "net": inc - exp, "count": cnt})
        return out

    def list_available_months(self, *, scope: str | None = None) -> list[str]:
        scope_sql, scope_params, _sid, _slabel = resolve_scope_filter(scope)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT DISTINCT year_month FROM transactions WHERE archived = 0 AND {scope_sql} AND year_month != '' ORDER BY year_month DESC",
                scope_params,
            ).fetchall()
        return [str(r["year_month"]) for r in rows]

    def list_filter_options(self, *, scope: str | None = None) -> dict[str, list[str]]:
        scope_sql, scope_params, _sid, _slabel = resolve_scope_filter(scope)
        with self._connect() as conn:
            def _distinct(col: str) -> list[str]:
                rows = conn.execute(
                    f"SELECT DISTINCT {col} AS v FROM transactions WHERE archived = 0 AND {scope_sql} AND {col} IS NOT NULL AND {col} != '' ORDER BY v ASC",
                    scope_params,
                ).fetchall()
                return [str(r["v"]) for r in rows]

            return {
                "months": self.list_available_months(scope=scope),
                "categories_l1": _distinct("category_l1"),
                "categories": _distinct("category"),
                "payments": _distinct("payment_method"),
                "projects": _distinct("project"),
                "necessities": _distinct("necessity"),
                "tx_types": _distinct("tx_type"),
            }

    def query_transactions(
        self,
        *,
        year_month: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        category: str | None = None,
        payment: str | None = None,
        project: str | None = None,
        necessity: str | None = None,
        tx_type: str | None = None,
        advance_status: str | None = None,
        q: str | None = None,
        scope: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        scope_sql, scope_params, _sid, _slabel = resolve_scope_filter(scope)
        clauses = ["archived = 0", scope_sql]
        params: list[Any] = list(scope_params)

        if year_month:
            clauses.append("year_month = ?")
            params.append(year_month)
        if start_date:
            clauses.append("date >= ?")
            params.append(start_date)
        if end_date:
            clauses.append("date <= ?")
            params.append(end_date)
        if category:
            clauses.append("(category = ? OR category LIKE ? OR category_l1 = ? OR category_l2 = ?)")
            params.extend([category, f"{category}/%", category, category])
        if payment:
            clauses.append("payment_method = ?")
            params.append(payment)
        if project:
            clauses.append("project = ?")
            params.append(project)
        if necessity:
            clauses.append("necessity = ?")
            params.append(necessity)
        if tx_type:
            clauses.append("tx_type = ?")
            params.append(tx_type)
        if advance_status:
            clauses.append("advance_status = ?")
            params.append(advance_status)
        if q:
            like = f"%{q.strip()}%"
            clauses.append("(item LIKE ? OR detail LIKE ? OR note LIKE ? OR category LIKE ? OR counterparty LIKE ?)")
            params.extend([like, like, like, like, like])

        where_sql = " AND ".join(clauses)
        with self._connect() as conn:
            agg = conn.execute(
                f"SELECT COUNT(*) AS cnt, COALESCE(SUM(twd_amount), 0) AS total FROM transactions WHERE {where_sql}",
                params,
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT page_id, transaction_id, date, item, currency, original_amount,
                       fx_rate, fee, twd_amount, category, category_l1, category_l2,
                       project, payment_method, necessity, tx_type, advance_status,
                       counterparty, detail, note
                FROM transactions
                WHERE {where_sql}
                ORDER BY date DESC, transaction_id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, int(limit), int(offset)],
            ).fetchall()

        return {
            "total_count": int(agg["cnt"] or 0),
            "total_twd": round(float(agg["total"] or 0.0)),
            "items": [dict(r) for r in rows],
        }

    # ------------------------------------------------------------------
    # Advance receivable / payable summary & smart settlement
    # ------------------------------------------------------------------
    def get_advance_summary(self, *, scope: str | None = None) -> dict[str, Any]:
        scope_sql, scope_params, scope_id, scope_label = resolve_scope_filter(scope)
        with self._connect() as conn:
            rec_rows = conn.execute(
                f"""
                SELECT COALESCE(NULLIF(project, ''), '日常') AS project,
                       COALESCE(SUM(CASE WHEN twd_amount > 0 THEN twd_amount ELSE 0 END), 0) AS paid_out,
                       COALESCE(SUM(CASE WHEN twd_amount < 0 THEN -twd_amount ELSE 0 END), 0) AS repaid,
                       COALESCE(SUM(twd_amount), 0) AS balance,
                       COUNT(*) AS count,
                       MAX(date) AS latest_date
                FROM transactions
                WHERE archived = 0 AND {scope_sql} AND advance_status = '代墊'
                GROUP BY project
                ORDER BY latest_date DESC, balance DESC
                """,
                scope_params,
            ).fetchall()

            pay_rows = conn.execute(
                f"""
                SELECT COALESCE(NULLIF(project, ''), '日常') AS project,
                       COALESCE(NULLIF(counterparty, ''), '未填對象') AS counterparty,
                       COALESCE(SUM(twd_amount), 0) AS balance,
                       COUNT(*) AS count,
                       MAX(date) AS latest_date
                FROM transactions
                WHERE archived = 0 AND {scope_sql} AND advance_status = '需支付'
                GROUP BY project, counterparty
                ORDER BY latest_date DESC, balance DESC
                """,
                scope_params,
            ).fetchall()

        receivables = [
            {
                "project": str(r["project"]),
                "paid_out": round(float(r["paid_out"] or 0)),
                "repaid": round(float(r["repaid"] or 0)),
                "balance": round(float(r["balance"] or 0)),
                "count": int(r["count"] or 0),
                "latest_date": str(r["latest_date"] or ""),
            }
            for r in rec_rows
        ]
        payables = [
            {
                "project": str(r["project"]),
                "counterparty": str(r["counterparty"]),
                "balance": round(float(r["balance"] or 0)),
                "count": int(r["count"] or 0),
                "latest_date": str(r["latest_date"] or ""),
            }
            for r in pay_rows
        ]
        return {
            "scope": scope_id,
            "scope_label": scope_label,
            "total_receivable": sum(x["balance"] for x in receivables),
            "total_payable": sum(x["balance"] for x in payables),
            "receivables": receivables,
            "payables": payables,
        }

    def settle_project_advances(
        self,
        project: str,
        *,
        force: bool = False,
        record_surplus_as_income: bool = False,
        surplus_payment_method: str = "合庫",
        sync_before: bool = True,
    ) -> dict[str, Any]:
        """Settle all active '代墊' rows in a project -> '已收款'.

        Safety policy:
        - balance == 0: settles immediately.
        - balance > 0 (unpaid) and not force: returns status='needs_confirm', reason='unpaid_balance'.
        - balance < 0 (overpaid surplus) and not force: returns status='needs_confirm', reason='surplus'.
        """
        proj = (project or "").strip()
        if not proj:
            return {"status": "error", "message": "請指定要結清的專案名稱。"}

        if sync_before:
            try:
                self.sync_from_notion(full=False)
            except Exception as exc:
                logger.warning("Incremental sync skipped before settle: %s", exc)

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT page_id, transaction_id, date, item, twd_amount, payment_method, counterparty
                FROM transactions
                WHERE archived = 0 AND project = ? AND advance_status = '代墊'
                ORDER BY date ASC
                """,
                (proj,),
            ).fetchall()

        if not rows:
            return {"status": "empty", "project": proj, "message": f"ℹ️ 專案「{proj}」目前沒有待收回的代墊紀錄。"}

        paid_out = round(sum(float(r["twd_amount"]) for r in rows if float(r["twd_amount"] or 0) > 0))
        repaid = round(sum(-float(r["twd_amount"]) for r in rows if float(r["twd_amount"] or 0) < 0))
        balance = round(sum(float(r["twd_amount"] or 0) for r in rows))

        if balance > 0 and not force:
            return {
                "status": "needs_confirm",
                "reason": "unpaid_balance",
                "project": proj,
                "count": len(rows),
                "paid_out": paid_out,
                "repaid": repaid,
                "balance": balance,
                "message": f"⚠️ 「{proj}」尚有待收回餘額 NT${balance:,}（墊出 NT${paid_out:,}／已收 NT${repaid:,}，共 {len(rows)} 筆），尚未歸零。",
            }

        if balance < 0 and not force:
            surplus = abs(balance)
            return {
                "status": "needs_confirm",
                "reason": "surplus",
                "project": proj,
                "count": len(rows),
                "paid_out": paid_out,
                "repaid": repaid,
                "balance": balance,
                "surplus": surplus,
                "message": f"💡 「{proj}」已收齊，且多收零頭 NT${surplus:,}（墊出 NT${paid_out:,}／實收 NT${repaid:,}，共 {len(rows)} 筆）。",
            }

        # Perform Notion PATCH for every page_id -> 代墊狀態 = 已收款
        if not NOTION_TOKEN:
            return {"status": "error", "message": "NOTION_TOKEN not configured"}
        headers = {
            "Authorization": f"Bearer {NOTION_TOKEN}",
            "Content-Type": "application/json",
            "Notion-Version": NOTION_VERSION,
        }
        settled_ids: list[str] = []
        failed_ids: list[str] = []
        for r in rows:
            pid = str(r["page_id"])
            if pid.startswith("local:"):
                settled_ids.append(pid)
                continue
            try:
                resp = requests.patch(
                    f"https://api.notion.com/v1/pages/{pid}",
                    json={"properties": {"代墊狀態": {"select": {"name": "已收款"}}}},
                    headers=headers,
                    timeout=15,
                )
                if resp.status_code == 200:
                    settled_ids.append(pid)
                else:
                    logger.error("Failed to settle page %s: %s %s", pid, resp.status_code, resp.text[:200])
                    failed_ids.append(pid)
            except Exception as exc:
                logger.error("Exception settling page %s: %s", pid, exc)
                failed_ids.append(pid)

        if settled_ids:
            ph = ",".join("?" for _ in settled_ids)
            with self._connect() as conn:
                conn.execute(f"UPDATE transactions SET advance_status = '已收款' WHERE page_id IN ({ph})", settled_ids)

        surplus_recorded = 0
        if record_surplus_as_income and balance < 0 and not failed_ids:
            from app.pipeline.normalize import build_batch_id
            from app.services.notion_service import NotionService

            surplus_amt = abs(balance)
            today_str = datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d")
            tx_id = build_batch_id(today_str, use_current_time=True)
            # Pick last repayment's payment method if available
            repay_methods = [str(r["payment_method"]) for r in rows if float(r["twd_amount"] or 0) < 0 and str(r["payment_method"] or "") not in ("", "N/A")]
            pay_method = repay_methods[-1] if repay_methods else surplus_payment_method
            surplus_entry = BookkeepingEntry(
                intent="bookkeeping",
                日期=today_str,
                時間=None,
                品項=f"{proj} 代墊零頭溢收",
                原幣別="TWD",
                原幣金額=float(surplus_amt),
                匯率=1.0,
                付款方式=pay_method,
                交易ID=tx_id,
                明細說明=f"團費代墊結清溢收（墊出 {paid_out}／實收 {repaid}）",
                分類="收入/其他",
                交易類型="收入",
                專案=proj,
                必要性="N/A",
                代墊狀態="無",
                收款支付對象="團員",
                附註="",
            )
            if NotionService().create_page(surplus_entry):
                surplus_recorded = surplus_amt
                try:
                    self.upsert_rows([_entry_to_row(surplus_entry)])
                except Exception:
                    pass

        if failed_ids:
            return {
                "status": "partial",
                "project": proj,
                "settled_count": len(settled_ids),
                "failed_count": len(failed_ids),
                "message": f"⚠️ 「{proj}」已結清 {len(settled_ids)} 筆，另有 {len(failed_ids)} 筆更新失敗。",
            }

        extra = f"（並已將零頭 NT${surplus_recorded:,} 記為「收入/其他」）" if surplus_recorded else ""
        return {
            "status": "ok",
            "project": proj,
            "settled_count": len(settled_ids),
            "paid_out": paid_out,
            "repaid": repaid,
            "balance": balance,
            "surplus_recorded": surplus_recorded,
            "message": f"✅ 已將「{proj}」共 {len(settled_ids)} 筆代墊結清為「已收款」{extra}！",
        }


def upsert_bookkeeping_entries_if_exists(entries: Iterable[BookkeepingEntry], *, db_path: str | Path | None = None) -> int:
    path = get_db_path(db_path)
    if not path.exists():
        return 0
    ledger = LocalLedger(path)
    return ledger.upsert_rows(_entry_to_row(e) for e in entries)


def delete_by_transaction_ids_if_exists(transaction_ids: Iterable[str], *, db_path: str | Path | None = None) -> int:
    path = get_db_path(db_path)
    if not path.exists():
        return 0
    ledger = LocalLedger(path)
    return ledger.delete_by_transaction_ids(transaction_ids)
