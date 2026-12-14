# -*- coding: utf-8 -*-
"""Cloud Invoice CSV importer, local SQLite invoice pool, and 3-layer lookup.

Supports:
- 雲端發票 App CSV export (消費時間,發票號碼,店家名稱,賣方統編,消費品項,單價,個數,小計,總計,備註)
- 發票存摺 / generic Taiwan e-invoice CSV exports with tolerant header aliases

Unified cleanup & dedupe rules:
1. Drop 0-dollar rows (e.g. 折抵 0).
2. Roll negative discounts back into their parent item and preserve original price
   + discount in item notes (no stray negative rows; sum always equals invoice total).
3. Detect delivery-platform fee invoices (Uber Eats 優食台灣 / Foodpanda 富胖達):
   if a larger Uber Eats / Foodpanda order already exists in ledger on the same day (±1d),
   mark as `included_in_order` instead of double-counting.
4. Dedupe against LocalLedger by single entry (TWD or foreign original_amount) AND
   by multi-entry batch_id sum.
5. For truly unlogged invoices: merge into 1 entry when all items share one category,
   or split by category into linked entries sharing one batch_id.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

from app.services.fast_bookkeeper import _load_allowed_categories, load_gemini_api_key
from app.services.gmail_scanner import DEFAULT_GMAIL_MODEL, FALLBACK_GMAIL_MODEL, GmailExpenseScanner
from app.services.local_ledger import LocalLedger

logger = logging.getLogger(__name__)
TAIPEI_TZ = ZoneInfo("Asia/Taipei")

_PLATFORM_TAX_IDS = {"83076928", "53775867"}  # 優食台灣 (Uber Eats), 富胖達 (Foodpanda)
_PLATFORM_SELLER_KEYWORDS = ("優食台灣", "uber eats", "富胖達", "foodpanda")
_PLATFORM_FEE_ITEM_KEYWORDS = ("外送費", "服務費", "送餐優惠", "平台費")
_PLATFORM_LEDGER_KEYWORDS = ("uber", "優步", "優食", "foodpanda", "富胖達", "熊貓")
_USD_SELLER_HINTS = ("openai",)
_ORDER_DISCOUNT_KEYWORDS = (
    "滿額",
    "滿千",
    "滿百",
    "折價券",
    "優惠券",
    "抵用券",
    "折扣券",
    "紅利折抵",
    "點數折抵",
    "整單",
    "全館",
    "會員折扣",
    "現折",
)


def decode_csv_bytes(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp950", "big5"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _parse_float(val: Any) -> float | None:
    s = str(val or "").replace(",", "").replace("$", "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_date_time(raw: str) -> tuple[str, str | None]:
    s = (raw or "").strip()
    if not s:
        return "", None
    # e.g. 2026/12/01 17:18:57 or 2026-12-01 17:18 or 115/12/01
    m = re.match(r"^(\d{3,4})[-/](\d{1,2})[-/](\d{1,2})(?:\s+(\d{1,2}:\d{2})(?::\d{2})?)?", s)
    if m:
        y = int(m.group(1))
        if y < 1911:
            y += 1911
        date_s = f"{y:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        time_s = m.group(4) or None
        return date_s, time_s
    return s[:10].replace("/", "-"), None


def _is_platform_fee_invoice(seller: str, tax_id: str, items: list[dict[str, Any]]) -> bool:
    s_low = (seller or "").lower()
    if (tax_id or "").strip() in _PLATFORM_TAX_IDS:
        return True
    if any(k in s_low for k in _PLATFORM_SELLER_KEYWORDS):
        return True
    pos_items = [it for it in items if float(it.get("subtotal") or 0) > 0]
    if pos_items and all(any(k in str(it.get("name") or "") for k in _PLATFORM_FEE_ITEM_KEYWORDS) for it in pos_items):
        return True
    return False


def _detect_currency(seller: str, items: list[dict[str, Any]], total: float) -> str:
    s_low = (seller or "").lower()
    joined = " ".join(str(it.get("name") or "") for it in items).lower()
    if any(h in s_low for h in _USD_SELLER_HINTS) and total < 200:
        return "USD"
    if ("$" in joined or "usd" in joined) and "nt$" not in joined and "twd" not in joined and total < 100:
        return "USD"
    return "TWD"


def _apply_discount_rollup(
    raw_items: list[dict[str, Any]],
    *,
    invoice_total: float,
    is_platform_fee: bool,
) -> tuple[list[dict[str, Any]], str]:
    """Apply Rule 0 (drop 0-dollar rows) and Rule 1 (roll negative discounts into parent items).

    Returns (cleaned_items, invoice_level_note).
    """
    non_zero = [dict(it) for it in raw_items if abs(float(it.get("subtotal") or 0)) > 1e-6]
    if not non_zero:
        return [], ""

    if is_platform_fee:
        pos_sum = sum(float(it["subtotal"]) for it in non_zero if float(it["subtotal"]) > 0)
        neg_sum = sum(float(it["subtotal"]) for it in non_zero if float(it["subtotal"]) < 0)
        parts = [f"{it['name']} {it['subtotal']:g}" for it in non_zero]
        note = "、".join(parts)
        if neg_sum < 0:
            note = f"原費 {pos_sum:g}，優惠折抵 {neg_sum:g}（{note}）"
        return [
            {
                "name": "外送與平台服務費",
                "qty": 1,
                "original_amount": pos_sum,
                "discount": neg_sum,
                "net_amount": round(invoice_total, 2),
                "note": note,
            }
        ], note

    # Walk sequentially:
    # - Order-wide discounts (e.g. 滿千折百 / 折價券 / 點數折抵) stay as their own negative discount row.
    # - Item-specific rebates (e.g. Costco 身體保養回饋金 -80 right after 艾惟諾保濕乳 369) roll into that item.
    cleaned: list[dict[str, Any]] = []
    order_discounts: list[dict[str, Any]] = []

    for it in non_zero:
        sub = float(it["subtotal"])
        name_s = str(it["name"]).strip()
        if sub > 0:
            cleaned.append(
                {
                    "name": name_s,
                    "qty": it.get("qty") or 1,
                    "original_amount": sub,
                    "discount": 0.0,
                    "net_amount": sub,
                    "note": "",
                    "is_discount": False,
                }
            )
        else:
            is_order_wide = (not cleaned) or any(k in name_s for k in _ORDER_DISCOUNT_KEYWORDS)
            if is_order_wide:
                order_discounts.append(
                    {
                        "name": name_s or "滿額／整單折扣",
                        "qty": 1,
                        "original_amount": sub,
                        "discount": sub,
                        "net_amount": round(sub, 2),
                        "note": "整單折扣",
                        "is_discount": True,
                    }
                )
            else:
                target = cleaned[-1]
                target["discount"] = round(float(target["discount"]) + sub, 2)
                target["net_amount"] = round(float(target["net_amount"]) + sub, 2)
                d_label = f"{name_s} {sub:g}"
                target["note"] = (
                    f"{target['note']}；{d_label}" if target["note"] else f"原價 {target['original_amount']:g}，{d_label}"
                )

    cleaned = [x for x in cleaned if float(x["net_amount"]) > 0]
    cleaned.extend(order_discounts)

    # Invoice-level coupon / point discount (e.g., 宏匯 subtotal 6653 vs total 6593 -> standalone -60 discount row)
    invoice_note = ""
    if cleaned and invoice_total > 0:
        cur_sum = round(sum(float(x["net_amount"]) for x in cleaned), 2)
        diff = round(invoice_total - cur_sum, 2)
        if diff <= -0.5:
            cleaned.append(
                {
                    "name": "整單折扣／折抵",
                    "qty": 1,
                    "original_amount": diff,
                    "discount": diff,
                    "net_amount": diff,
                    "note": f"發票小計 {cur_sum:g}，實付總計 {invoice_total:g}",
                    "is_discount": True,
                }
            )
            invoice_note = f"整單折抵 {diff:g}"
        elif diff >= 0.5:
            cleaned.append(
                {
                    "name": "其他費用／調整",
                    "qty": 1,
                    "original_amount": diff,
                    "discount": 0.0,
                    "net_amount": diff,
                    "note": f"發票差額調整 +{diff:g}",
                    "is_discount": False,
                }
            )
            invoice_note = f"差額調整 +{diff:g}"

    return cleaned, invoice_note


def parse_invoice_csv(raw_text: str) -> list[dict[str, Any]]:
    """Parse Taiwan cloud invoice CSV export into structured per-invoice records."""
    reader = csv.DictReader(io.StringIO(raw_text.strip()))
    if not reader.fieldnames:
        raise ValueError("CSV 檔案缺少欄位標題")

    def _pick(row: dict[str, Any], *names: str) -> str:
        for n in names:
            if n in row and row[n] is not None and str(row[n]).strip() != "":
                return str(row[n]).strip()
        return ""

    grouped: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    for idx, row in enumerate(reader):
        inv_no = _pick(row, "發票號碼", "發票字軌號碼", "invoice_no")
        if not inv_no:
            continue
        raw_dt = _pick(row, "消費時間", "發票日期", "消費日期", "日期")
        date_s, time_s = _parse_date_time(raw_dt)
        seller = _pick(row, "店家名稱", "賣方名稱", "商店名稱", "商家名稱")
        tax_id = _pick(row, "賣方統編", "統一編號", "統編")
        item_name = _pick(row, "消費品項", "品名", "商品名稱", "品項")
        unit_price = _parse_float(_pick(row, "單價"))
        qty = _parse_float(_pick(row, "個數", "數量")) or 1.0
        subtotal = _parse_float(_pick(row, "小計", "金額", "品項金額"))
        total = _parse_float(_pick(row, "總計", "總金額", "發票金額"))
        memo = _pick(row, "備註")

        if subtotal is None and unit_price is not None:
            subtotal = round(unit_price * qty, 2)

        if inv_no not in grouped:
            grouped[inv_no] = {
                "invoice_no": inv_no,
                "date": date_s,
                "time": time_s,
                "seller": seller,
                "seller_tax_id": tax_id,
                "total": total,
                "memo": memo,
                "raw_items": [],
            }
            order.append(inv_no)
        else:
            if total is not None and grouped[inv_no]["total"] is None:
                grouped[inv_no]["total"] = total
            if memo and not grouped[inv_no]["memo"]:
                grouped[inv_no]["memo"] = memo

        if item_name and subtotal is not None:
            grouped[inv_no]["raw_items"].append(
                {
                    "name": item_name,
                    "unit_price": unit_price,
                    "qty": int(qty) if float(qty).is_integer() else qty,
                    "subtotal": subtotal,
                }
            )

    invoices: list[dict[str, Any]] = []
    for inv_no in order:
        inv = grouped[inv_no]
        raw_items = inv["raw_items"]
        total = inv["total"]
        if total is None:
            total = round(sum(float(it["subtotal"]) for it in raw_items), 2)
        is_pf = _is_platform_fee_invoice(inv["seller"], inv["seller_tax_id"], raw_items)
        currency = _detect_currency(inv["seller"], raw_items, float(total))
        cleaned_items, inv_note = _apply_discount_rollup(
            raw_items,
            invoice_total=float(total),
            is_platform_fee=is_pf,
        )
        invoices.append(
            {
                "invoice_no": inv_no,
                "date": inv["date"],
                "time": inv["time"],
                "seller": inv["seller"],
                "seller_tax_id": inv["seller_tax_id"],
                "currency": currency,
                "total": round(float(total), 2),
                "is_platform_fee": is_pf,
                "items": cleaned_items,
                "raw_items": [x for x in raw_items if abs(float(x.get("subtotal") or 0)) > 1e-6],
                "invoice_note": inv_note or inv["memo"],
            }
        )
    return invoices


class InvoiceImporter:
    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        api_key: str | None = None,
        model: str | None = None,
    ):
        self.ledger = LocalLedger(db_path)
        self.scanner = GmailExpenseScanner(db_path=self.ledger.db_path, api_key=api_key)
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
                CREATE TABLE IF NOT EXISTS invoices (
                    invoice_no TEXT PRIMARY KEY,
                    date TEXT,
                    time TEXT,
                    seller TEXT,
                    seller_tax_id TEXT,
                    currency TEXT DEFAULT 'TWD',
                    total REAL,
                    is_platform_fee INTEGER DEFAULT 0,
                    items_json TEXT,
                    raw_items_json TEXT,
                    match_status TEXT,
                    match_note TEXT,
                    imported_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_inv_date ON invoices(date);
                CREATE INDEX IF NOT EXISTS idx_inv_status ON invoices(match_status);
                """
            )

    def _match_invoice_against_ledger(self, inv: dict[str, Any]) -> tuple[str, str]:
        """Match invoice against local SQLite ledger (single, batch sum, and platform fee inclusion)."""
        date_s = str(inv.get("date") or "")[:10]
        total = abs(float(inv.get("total") or 0))
        cur = str(inv.get("currency") or "TWD").upper()
        if not date_s or total <= 0:
            return "unlogged", ""

        try:
            d = datetime.strptime(date_s, "%Y-%m-%d").date()
        except ValueError:
            return "unlogged", ""

        d_min = (d - timedelta(days=2)).strftime("%Y-%m-%d")
        d_max = (d + timedelta(days=2)).strftime("%Y-%m-%d")
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT transaction_id, batch_id, date, item, payment_method, currency,
                       original_amount, twd_amount, detail
                FROM transactions
                WHERE archived = 0 AND date >= ? AND date <= ?
                """,
                (d_min, d_max),
            ).fetchall()

        # 1) Delivery-platform fee inclusion check (Uber Eats / Foodpanda)
        if inv.get("is_platform_fee"):
            d1_min = (d - timedelta(days=1)).strftime("%Y-%m-%d")
            d1_max = (d + timedelta(days=1)).strftime("%Y-%m-%d")
            for r in rows:
                r_date = str(r["date"] or "")
                if not (d1_min <= r_date <= d1_max):
                    continue
                txt = f"{r['item'] or ''} {r['detail'] or ''}".lower()
                r_twd = abs(float(r["twd_amount"] or r["original_amount"] or 0))
                if any(k in txt for k in _PLATFORM_LEDGER_KEYWORDS) and r_twd > total:
                    return (
                        "included_in_order",
                        f"已包含在 {r_date} {r['item']}（NT${round(r_twd):,}）內，免重複記帳",
                    )
            return (
                "platform_fee_unlinked",
                f"偵測到外送平台費發票 NT${round(total):,}，但當天帳本尚無對應外送訂單（請確認整筆訂單是否漏記）",
            )

        # 2) Exact single-entry match (TWD or foreign original_amount)
        for r in rows:
            r_cur = str(r["currency"] or "TWD").upper()
            r_orig = abs(float(r["original_amount"] or 0))
            r_twd = abs(float(r["twd_amount"] or 0))
            if cur == "TWD":
                if r_twd > 0 and abs(r_twd - total) <= 2.0:
                    return "matched_single", f"已入帳：{r['date']} {r['item']}（NT${round(r_twd):,}）"
                if r_cur == "TWD" and r_orig > 0 and abs(r_orig - total) <= 1.0:
                    return "matched_single", f"已入帳：{r['date']} {r['item']}（NT${round(r_orig):,}）"
            else:
                if r_cur == cur and r_orig > 0 and abs(r_orig - total) <= 1.0:
                    return "matched_single", f"已入帳：{r['date']} {r['item']}（{cur} {r_orig:g} ≈ NT${round(r_twd):,}）"

        # 3) Multi-entry batch sum match (for split expenses sharing a batch_id)
        if cur == "TWD":
            by_batch: dict[str, list[sqlite3.Row]] = defaultdict(list)
            for r in rows:
                bid = str(r["batch_id"] or "").strip()
                if not bid:
                    tid = str(r["transaction_id"] or "")
                    if tid and "-" in tid and len(tid) >= 3 and tid[-3] == "-":
                        bid = tid.rsplit("-", 1)[0]
                if bid:
                    by_batch[bid].append(r)
            for bid, grp in by_batch.items():
                if len(grp) < 2:
                    continue
                s_twd = sum(abs(float(x["twd_amount"] or x["original_amount"] or 0)) for x in grp)
                if abs(s_twd - total) <= 2.0:
                    items_s = "＋".join(str(x["item"] or "") for x in grp[:3])
                    return "matched_batch", f"已拆筆入帳（同批次 {len(grp)} 筆合計 NT${round(s_twd):,}：{items_s}）"

        return "unlogged", ""

    def _plan_entries_with_gemini(self, inv: dict[str, Any]) -> list[dict[str, Any]]:
        """Classify each cleaned invoice item individually so caller can choose per_item / by_category / merged."""
        items = inv.get("items") or []
        if not items:
            return []
        cats = "、".join(_load_allowed_categories())
        sys_prompt = f"""你是台灣雲端發票品項分類器。
請為下方發票中的「每一個品項」（依原順序與 index 一一對應，不可合併、不可增減筆數）填入簡潔易讀的品項名稱、分類與必要性。
規則：
- AI 訂閱（Anthropic/Claude/OpenAI）分類請選 `系統/虛擬服務`。
- 若該項為 `is_discount: true`（整單折扣／滿額折抵，金額為負數），分類請選這張發票主要商品的分類（或 `家庭/雜項`），必要性填 `必要日常支出`。

回傳單一 JSON（無 markdown 圍欄）：
{{
  "items": [
    {{
      "index": 0,
      "品項": "簡潔易讀名稱",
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
                "name": it["name"],
                "qty": it.get("qty") or 1,
                "net_amount": it["net_amount"],
                "note": it.get("note") or "",
                "is_discount": bool(it.get("is_discount")),
            }
            for i, it in enumerate(items)
        ]
        user_payload = {"date": inv["date"], "seller": inv["seller"], "items": compact}
        models = [self.model]
        if self.fallback_model and self.fallback_model != self.model:
            models.append(self.fallback_model)

        by_idx: dict[int, dict[str, Any]] = {}
        for m in models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
            payload = {
                "systemInstruction": {"parts": [{"text": sys_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": json.dumps(user_payload, ensure_ascii=False)}]}],
                "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json"},
            }
            try:
                resp = requests.post(url, params={"key": self.api_key}, json=payload, timeout=30)
                if resp.status_code in (404, 429, 500, 503) and m != models[-1]:
                    continue
                if resp.status_code != 200:
                    raise RuntimeError(f"Gemini HTTP {resp.status_code}")
                cands = resp.json().get("candidates") or []
                parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
                raw = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
                if raw.startswith("```"):
                    raw = raw.strip("`")
                    if raw.lower().startswith("json"):
                        raw = raw[4:].strip()
                data = json.loads(raw)
                for row in data.get("items") or []:
                    if isinstance(row, dict) and row.get("index") is not None:
                        by_idx[int(row["index"])] = row
                if by_idx:
                    break
            except Exception as exc:
                logger.warning("Gemini invoice item classification failed (%s): %s", m, exc)
                if m != models[-1]:
                    continue

        out: list[dict[str, Any]] = []
        for i, it in enumerate(items):
            meta = by_idx.get(i) or {}
            qty = it.get("qty") or 1
            qty_tag = f" x{qty}" if qty and qty != 1 else ""
            detail_parts = []
            if it.get("note"):
                detail_parts.append(str(it["note"]))
            if not detail_parts and inv.get("seller"):
                detail_parts.append(f"{inv['seller'][:18]}（發票 {inv['invoice_no']}）")
            out.append(
                {
                    "品項": str(meta.get("品項") or it["name"]).strip() + qty_tag,
                    "金額": float(it["net_amount"]),
                    "分類": str(meta.get("分類") or "家庭/雜項").strip(),
                    "必要性": str(meta.get("必要性") or "必要日常支出").strip(),
                    "明細說明": "；".join(detail_parts)[:180],
                    "is_discount": bool(it.get("is_discount")),
                }
            )
        return out

    def _build_booking_modes(
        self,
        *,
        inv: dict[str, Any],
        per_item_planned: list[dict[str, Any]],
        pay_guess: str,
    ) -> dict[str, list[dict[str, Any]]]:
        """Build 3 deterministic booking options: per_item, by_category, and merged."""
        def _to_entry(row: dict[str, Any]) -> dict[str, Any]:
            return {
                "日期": inv["date"],
                "時間": inv["time"],
                "品項": str(row["品項"]).strip(),
                "原幣別": inv["currency"],
                "原幣金額": round(float(row["金額"]), 2),
                "付款方式": pay_guess,
                "分類": str(row["分類"]).strip(),
                "必要性": str(row["必要性"]).strip(),
                "專案": "日常",
                "交易類型": "支出",
                "明細說明": str(row.get("明細說明") or "").strip(),
            }

        per_item_entries = [_to_entry(r) for r in per_item_planned if abs(float(r.get("金額") or 0)) > 1e-6]

        # by_category: group positive items by category; keep standalone order discounts separate
        cat_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        cat_order: list[str] = []
        discount_rows: list[dict[str, Any]] = []
        for r in per_item_planned:
            if r.get("is_discount") or float(r.get("金額") or 0) < 0:
                discount_rows.append(r)
                continue
            cat = str(r["分類"]).strip()
            if cat not in cat_groups:
                cat_order.append(cat)
            cat_groups[cat].append(r)

        by_cat_entries: list[dict[str, Any]] = []
        for cat in cat_order:
            grp = cat_groups[cat]
            if len(grp) == 1:
                by_cat_entries.append(_to_entry(grp[0]))
            else:
                grp_sum = round(sum(float(x["金額"]) for x in grp), 2)
                names_short = "＋".join(str(x["品項"]).strip()[:12] for x in grp[:3])
                if len(grp) > 3:
                    names_short += f" 等{len(grp)}項"
                details = "、".join(
                    f"{x['品項']} {float(x['金額']):g}" + (f"({x['明細說明']})" if x.get("明細說明") and "發票" not in x["明細說明"] else "")
                    for x in grp
                )
                by_cat_entries.append(
                    _to_entry(
                        {
                            "品項": names_short,
                            "金額": grp_sum,
                            "分類": cat,
                            "必要性": grp[0]["必要性"],
                            "明細說明": details[:200],
                        }
                    )
                )
        for dr in discount_rows:
            by_cat_entries.append(_to_entry(dr))

        # merged: 1 single entry with exact invoice total
        dominant = max(
            [r for r in per_item_planned if float(r.get("金額") or 0) > 0] or per_item_planned,
            key=lambda x: float(x.get("金額") or 0),
        )
        seller_short = re.sub(r"(股份有限公司|有限公司|分公司).*$", "", inv.get("seller") or "").strip()[:12]
        if len(per_item_planned) == 1:
            merged_entries = list(per_item_entries)
        else:
            item_preview = "＋".join(str(r["品項"]).strip()[:10] for r in per_item_planned if float(r["金額"]) > 0)[:28]
            all_detail = "、".join(f"{r['品項']} {float(r['金額']):g}" for r in per_item_planned)
            merged_entries = [
                _to_entry(
                    {
                        "品項": f"{seller_short} {item_preview}".strip() if seller_short else item_preview,
                        "金額": float(inv["total"]),
                        "分類": dominant["分類"],
                        "必要性": dominant["必要性"],
                        "明細說明": all_detail[:220],
                    }
                )
            ]

        return {
            "per_item": per_item_entries,
            "by_category": by_cat_entries,
            "merged": merged_entries,
        }

    def _guess_payment_method(self, seller: str) -> str:
        s = (seller or "").lower()
        if "好市多" in s or "costco" in s:
            return "富邦 Costco"
        if "anthropic" in s or "openai" in s or "apple" in s:
            return "大戶信用卡"
        return "N/A"

    def get_import_status(self) -> dict[str, Any]:
        """Return stored invoice date coverage and latest CSV import metadata."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt, MIN(date) AS min_date, MAX(date) AS max_date, MAX(imported_at) AS max_imp
                FROM invoices
                """
            ).fetchone()
            meta: dict[str, str] = {}
            try:
                for mr in conn.execute("SELECT key, value FROM sync_meta WHERE key LIKE 'last_invoice_import_%'").fetchall():
                    meta[str(mr["key"])] = str(mr["value"] or "")
            except sqlite3.OperationalError:
                pass

        def _int_or_none(k: str) -> int | None:
            v = meta.get(k, "")
            return int(v) if v.isdigit() else None

        return {
            "total_stored": int(row["cnt"] or 0) if row else 0,
            "min_date": (row["min_date"] or "") if row else "",
            "max_date": (row["max_date"] or "") if row else "",
            "last_imported_at": meta.get("last_invoice_import_at") or ((row["max_imp"] or "") if row else ""),
            "last_import_total": _int_or_none("last_invoice_import_total"),
            "last_import_new": _int_or_none("last_invoice_import_new"),
            "last_import_skipped": _int_or_none("last_invoice_import_skipped"),
        }

    def _load_existing_invoice_states(self, invoice_nos: list[str]) -> dict[str, dict[str, str]]:
        if not invoice_nos:
            return {}
        states: dict[str, dict[str, str]] = {}
        with self._connect() as conn:
            placeholders = ",".join("?" for _ in invoice_nos)
            for r in conn.execute(
                f"SELECT invoice_no, match_status, match_note FROM invoices WHERE invoice_no IN ({placeholders})",
                invoice_nos,
            ).fetchall():
                states[str(r["invoice_no"])] = {
                    "match_status": str(r["match_status"] or ""),
                    "match_note": str(r["match_note"] or ""),
                    "candidate_status": "",
                }
            msg_ids = [f"inv:{no}" for no in invoice_nos]
            for r in conn.execute(
                f"""
                SELECT message_id, status
                FROM gmail_candidates
                WHERE message_id IN ({placeholders})
                ORDER BY id ASC
                """,
                msg_ids,
            ).fetchall():
                mid = str(r["message_id"] or "")
                inv_no = mid[4:] if mid.startswith("inv:") else ""
                if not inv_no:
                    continue
                entry = states.setdefault(inv_no, {"match_status": "", "match_note": "", "candidate_status": ""})
                entry["candidate_status"] = str(r["status"] or "")
        return states

    def import_csv(
        self,
        raw_text: str,
        *,
        dry_run: bool = False,
        sync_ledger: bool = True,
        enqueue_candidates: bool = True,
    ) -> dict[str, Any]:
        if sync_ledger:
            try:
                self.ledger.sync_from_notion(full=False)
            except Exception as exc:
                logger.warning("Notion sync before invoice import failed: %s", exc)

        invoices = parse_invoice_csv(raw_text)
        now_iso = datetime.now(TAIPEI_TZ).isoformat()
        existing_states = self._load_existing_invoice_states([inv["invoice_no"] for inv in invoices])

        skipped_existing: list[dict[str, Any]] = []
        matched: list[dict[str, Any]] = []
        included_platform: list[dict[str, Any]] = []
        platform_alerts: list[dict[str, Any]] = []
        unlogged: list[dict[str, Any]] = []
        created_candidates: list[dict[str, Any]] = []

        for inv in invoices:
            prev = existing_states.get(inv["invoice_no"])
            prev_status = (prev or {}).get("match_status", "")
            prev_cand_status = (prev or {}).get("candidate_status", "")

            # Already resolved (ignored/booked) or already matched in a previous import -> skip cleanly (0 tokens)
            if prev_status in ("ignored", "booked", "matched_single", "matched_batch", "included_in_order") or prev_cand_status in ("ignored", "booked"):
                inv["match_status"] = prev_status or prev_cand_status
                inv["match_note"] = (prev or {}).get("match_note", "")
                skipped_existing.append(inv)
                continue

            status, note = self._match_invoice_against_ledger(inv)
            inv["match_status"] = status
            inv["match_note"] = note

            # Previously imported & still unlogged, with an active pending candidate already in queue -> skip Gemini
            if status == "unlogged" and prev is not None and prev_cand_status == "pending":
                skipped_existing.append(inv)
                continue

            if not dry_run:
                with self._connect() as conn:
                    conn.execute(
                        """
                        INSERT INTO invoices (
                            invoice_no, date, time, seller, seller_tax_id, currency, total,
                            is_platform_fee, items_json, raw_items_json, match_status, match_note, imported_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(invoice_no) DO UPDATE SET
                            items_json = excluded.items_json,
                            raw_items_json = excluded.raw_items_json,
                            match_status = excluded.match_status,
                            match_note = excluded.match_note,
                            imported_at = excluded.imported_at
                        """,
                        (
                            inv["invoice_no"],
                            inv["date"],
                            inv["time"],
                            inv["seller"],
                            inv["seller_tax_id"],
                            inv["currency"],
                            inv["total"],
                            1 if inv["is_platform_fee"] else 0,
                            json.dumps(inv["items"], ensure_ascii=False),
                            json.dumps(inv["raw_items"], ensure_ascii=False),
                            status,
                            note,
                            now_iso,
                        ),
                    )

            if status in ("matched_single", "matched_batch"):
                matched.append(inv)
            elif status == "included_in_order":
                included_platform.append(inv)
            elif status == "platform_fee_unlinked":
                platform_alerts.append(inv)
            else:
                planned = self._plan_entries_with_gemini(inv)
                inv["planned_entries"] = planned
                unlogged.append(inv)

                if enqueue_candidates and not dry_run:
                    if self.scanner._has_similar_pending_candidate(
                        date_str=inv["date"],
                        currency=inv["currency"],
                        original_amount=inv["total"],
                        twd_estimate=inv["total"],
                    ):
                        continue
                    pay_guess = self._guess_payment_method(inv["seller"])
                    modes = self._build_booking_modes(
                        inv=inv,
                        per_item_planned=planned,
                        pay_guess=pay_guess,
                    )
                    if len(modes["per_item"]) == 1:
                        pe = planned[0]
                        cand = {
                            "message_id": f"inv:{inv['invoice_no']}",
                            "date": inv["date"],
                            "time": inv["time"],
                            "item": str(pe["品項"]).strip(),
                            "currency": inv["currency"],
                            "original_amount": float(pe["金額"]),
                            "twd_estimate": float(pe["金額"]),
                            "payment_method": pay_guess,
                            "category": str(pe["分類"]).strip(),
                            "necessity": str(pe["必要性"]).strip(),
                            "project": "日常",
                            "tx_type": "支出",
                            "detail": str(pe.get("明細說明") or "").strip(),
                            "sender": inv["seller"],
                            "subject": f"雲端發票 {inv['invoice_no']}（{inv['seller']}）",
                            "rule_id": "",
                            "rule_mode": "",
                            "target_account": "",
                            "source_kind": "invoice_csv",
                            "entries_json": "",
                        }
                    else:
                        default_mode = "per_item"
                        summary_item = "＋".join(str(pe["品項"]).strip() for pe in planned[:3])
                        if len(planned) > 3:
                            summary_item += f" 等{len(planned)}項"
                        summary_detail = " ｜ ".join(
                            f"{pe['品項']} {float(pe['金額']):g}（{pe['分類']}）"
                            for pe in planned
                        )
                        cand = {
                            "message_id": f"inv:{inv['invoice_no']}",
                            "date": inv["date"],
                            "time": inv["time"],
                            "item": summary_item,
                            "currency": inv["currency"],
                            "original_amount": float(inv["total"]),
                            "twd_estimate": float(inv["total"]),
                            "payment_method": pay_guess,
                            "category": f"可選拆帳（{len(modes['per_item'])}項）",
                            "necessity": str(planned[0].get("必要性") or "必要日常支出"),
                            "project": "日常",
                            "tx_type": "支出",
                            "detail": summary_detail[:240],
                            "sender": inv["seller"],
                            "subject": f"雲端發票 {inv['invoice_no']}（{inv['seller']}）",
                            "rule_id": "",
                            "rule_mode": "multi_split",
                            "target_account": "",
                            "source_kind": "invoice_csv",
                            "entries_json": json.dumps(
                                {"default_mode": default_mode, "modes": modes},
                                ensure_ascii=False,
                            ),
                        }
                    cand["id"] = self.scanner.create_manual_candidate(cand)
                    created_candidates.append(cand)

        new_count = len(invoices) - len(skipped_existing)
        if not dry_run:
            try:
                self.ledger.set_meta("last_invoice_import_at", now_iso)
                self.ledger.set_meta("last_invoice_import_total", str(len(invoices)))
                self.ledger.set_meta("last_invoice_import_new", str(new_count))
                self.ledger.set_meta("last_invoice_import_skipped", str(len(skipped_existing)))
            except Exception as exc:
                logger.warning("Failed persisting invoice import meta: %s", exc)

        return {
            "status": "ok" if not dry_run else "dry_run",
            "total_invoices": len(invoices),
            "new_invoices_count": new_count,
            "skipped_existing_count": len(skipped_existing),
            "matched_count": len(matched),
            "included_platform_count": len(included_platform),
            "platform_alerts_count": len(platform_alerts),
            "unlogged_count": len(unlogged),
            "candidates_created": len(created_candidates),
            "matched": matched,
            "included_platform": included_platform,
            "platform_alerts": platform_alerts,
            "unlogged": unlogged,
            "created_candidates": created_candidates,
            "import_status": self.get_import_status(),
        }

    def list_invoices(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT i.*,
                       c.id AS candidate_id,
                       c.status AS candidate_status,
                       c.item AS candidate_item,
                       c.payment_method AS candidate_payment,
                       c.rule_mode AS candidate_rule_mode,
                       c.detail AS candidate_detail,
                       c.entries_json AS candidate_entries_json
                FROM invoices i
                LEFT JOIN gmail_candidates c
                  ON c.message_id = ('inv:' || i.invoice_no)
                 AND c.id = (
                     SELECT MAX(c2.id) FROM gmail_candidates c2
                     WHERE c2.message_id = ('inv:' || i.invoice_no)
                 )
                ORDER BY
                  CASE WHEN i.match_status = 'unlogged' AND COALESCE(c.status, 'pending') = 'pending' THEN 0 ELSE 1 END,
                  i.date DESC, i.time DESC, i.invoice_no DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["items"] = json.loads(d.get("items_json") or "[]")
            except Exception:
                d["items"] = []
            out.append(d)
        return out

    def lookup_for_transaction(
        self,
        *,
        date_str: str,
        twd_amount: float,
        currency: str = "TWD",
        original_amount: float | None = None,
    ) -> list[dict[str, Any]]:
        """Find matching invoice(s) in local SQLite pool within ±2 days for CC/Gmail enrichment."""
        if not date_str:
            return []
        try:
            d = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
        except ValueError:
            return []
        d_min = (d - timedelta(days=2)).strftime("%Y-%m-%d")
        d_max = (d + timedelta(days=2)).strftime("%Y-%m-%d")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM invoices WHERE date >= ? AND date <= ?",
                (d_min, d_max),
            ).fetchall()

        target_twd = abs(float(twd_amount or 0))
        target_orig = abs(float(original_amount or 0))
        cur = (currency or "TWD").upper()
        hits: list[dict[str, Any]] = []

        for r in rows:
            r_cur = str(r["currency"] or "TWD").upper()
            r_tot = abs(float(r["total"] or 0))
            matched = False
            if r_cur == "TWD" and target_twd > 0 and abs(r_tot - target_twd) <= 2.0:
                matched = True
            elif cur != "TWD" and r_cur == cur and target_orig > 0 and abs(r_tot - target_orig) <= 1.0:
                matched = True
            if matched:
                d_row = dict(r)
                try:
                    d_row["items"] = json.loads(d_row.get("items_json") or "[]")
                except Exception:
                    d_row["items"] = []
                hits.append(d_row)
        return hits


def format_invoice_items_brief(inv: dict[str, Any]) -> str:
    items = inv.get("items") or []
    parts = []
    for it in items[:5]:
        s = f"{it['name']} {float(it['net_amount']):g}"
        if it.get("note"):
            s += f"（{it['note']}）"
        parts.append(s)
    if len(items) > 5:
        parts.append(f"…共{len(items)}項")
    return f"{inv.get('seller', '')}：{'、'.join(parts)}"
