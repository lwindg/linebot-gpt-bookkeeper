# -*- coding: utf-8 -*-
"""Interactive Telegram credit-card statement selection, reconciliation, and booking flow.

Mirrors the `/statements` dashboard workflow on the Telegram bot:
- List recent Gmail credit card PDFs & historical imported statements
- Decrypt & run `/cc` Notion reconciliation directly from Telegram
- Review pending/unmatched lines one-by-one:
  - Bind to suggested existing Notion ledger entries (single or batch)
  - 1-tap book unmatched line as a new transaction & auto-link
  - Natural-language / field-override edit with AI category & project inference before booking
  - Ignore or reopen statement lines
- Re-run matching (`rerun_reconcile`) and 1-tap credit card bill payment (`book_statement_payment`)
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from app.assistant_cli import _ASSISTANT_LAST_CREATED_KEY
from app.services.fast_bookkeeper import _load_allowed_categories
from app.services.gmail_scanner import GmailExpenseScanner
from app.services.kv_store import KVStore
from app.services.statement_pdf_runner import StatementPdfRunner
from app.shared.category_resolver import (
    _suggest_categories,
    allowed_categories,
    resolve_category_input,
)
from app.shared.necessity_resolver import is_allowed_necessity
from app.shared.payment_resolver import normalize_payment_method

logger = logging.getLogger("tg_bk_bot.cc")

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
DEFAULT_PAYER_ACCOUNTS = ["合庫", "台新 Richart", "大戶網銀"]
EDIT_SESSION_TTL_SEC = 900  # 15 minutes
RECENT_MENU_CACHE_TTL_SEC = 1800  # 30 minutes

_CANCEL_WORDS = {"取消", "cancel", "/cancel", "算了", "不要", "結束", "退出"}
_CC_TRIGGER_PHRASES = {
    "信用卡對帳",
    "信用卡帳單",
    "對帳單",
    "選信用卡帳單",
    "看信用卡帳單",
    "查信用卡帳單",
    "帳單對帳",
}

_FIELD_OVERRIDE_RE = re.compile(
    r"(分類|類別|專案|付款|卡別|必要性|類型|收支|備註|明細)\s*[:：]\s*([^\s]+)"
)


def is_cc_trigger_text(text: str) -> bool:
    cleaned = re.sub(r"\s+", "", (text or "").strip())
    return cleaned in _CC_TRIGGER_PHRASES


def format_line_amount(line: dict[str, Any]) -> str:
    twd = float(line.get("twd_amount") or 0.0)
    cur = str(line.get("currency") or "TWD").upper()
    fa = line.get("foreign_amount")
    if cur != "TWD" and fa is not None and float(fa) != 0:
        return f"{cur} {float(fa):g}（NT${round(twd):,}）"
    return f"NT${round(twd):,}"


def _truncate(text: str, max_len: int) -> str:
    s = str(text or "").strip()
    return s if len(s) <= max_len else s[: max_len - 1] + "…"


def _line_page_id(line: dict[str, Any]) -> str:
    """StatementPdfRunner returns `page_id`; accept `line_page_id` as fallback."""
    return str(line.get("page_id") or line.get("line_page_id") or "")


def parse_cc_edit_input(text: str) -> dict[str, str]:
    """Parse free-form edit text with optional `欄位:值` overrides."""
    raw = (text or "").strip()
    overrides: dict[str, str] = {}

    def _collect(match: re.Match[str]) -> str:
        key = match.group(1)
        val = match.group(2).strip()
        if key in ("分類", "類別"):
            overrides["category"] = val
        elif key == "專案":
            overrides["project"] = val
        elif key in ("付款", "卡別"):
            overrides["payment_method"] = val
        elif key == "必要性":
            overrides["necessity"] = val
        elif key in ("類型", "收支"):
            overrides["tx_type"] = val
        elif key in ("備註", "明細"):
            overrides["detail"] = val
        return " "

    remainder = _FIELD_OVERRIDE_RE.sub(_collect, raw)
    remainder = re.sub(r"\s+", " ", remainder).strip()
    overrides["item_text"] = remainder
    return overrides


def parse_cc_pay_input(
    text: str,
    *,
    default_amount: float | None = None,
    default_payer: str = "合庫",
    today: str | None = None,
) -> dict[str, Any]:
    """Parse custom bill payment text like `15800`, `15800 2026-12-20 台新 Richart`."""
    raw = (text or "").strip()
    eff_date = today or datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d")
    eff_payer = default_payer or "合庫"
    eff_amount = default_amount

    # Extract date (YYYY-MM-DD or MM/DD or MM-DD)
    date_match = re.search(r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b", raw)
    if date_match:
        eff_date = f"{date_match.group(1)}-{int(date_match.group(2)):02d}-{int(date_match.group(3)):02d}"
        raw = (raw[: date_match.start()] + " " + raw[date_match.end() :]).strip()
    else:
        md_match = re.search(r"\b(\d{1,2})/(\d{1,2})\b", raw)
        if md_match:
            yr = int(eff_date[:4])
            eff_date = f"{yr}-{int(md_match.group(1)):02d}-{int(md_match.group(2)):02d}"
            raw = (raw[: md_match.start()] + " " + raw[md_match.end() :]).strip()

    # Extract numeric amount (allowing commas)
    amt_match = re.search(r"(?<![A-Za-z0-9_])(\d[\d,]*(?:\.\d{1,2})?)", raw)
    if amt_match:
        try:
            eff_amount = round(float(amt_match.group(1).replace(",", "")), 2)
        except ValueError:
            eff_amount = None
        raw = (raw[: amt_match.start()] + " " + raw[amt_match.end() :]).strip()

    # Remaining text as payer account if provided
    rem = re.sub(r"\s+", " ", raw).strip()
    if rem:
        norm = normalize_payment_method(rem)
        eff_payer = norm if norm and norm != "N/A" else rem

    if eff_amount is None or eff_amount <= 0:
        return {"status": "error", "message": "請輸入有效的繳款金額（例：15800 或 15800 2026-12-20 台新 Richart）"}

    return {
        "status": "ok",
        "amount": eff_amount,
        "date": eff_date,
        "payer_account": eff_payer,
    }


class CreditCardTelegramFlow:
    """Stateful helper handling `/cc` commands, `cc:*` callbacks, and interactive line edits."""

    def __init__(
        self,
        bot: Any,
        *,
        runner_factory: Callable[[], StatementPdfRunner] | None = None,
        scanner_factory: Callable[[], GmailExpenseScanner] | None = None,
    ) -> None:
        self.bot = bot
        self._runner_factory = runner_factory or StatementPdfRunner
        self._scanner_factory = scanner_factory or GmailExpenseScanner

        self._seq = 0
        self._gmail_items: dict[str, dict[str, Any]] = {}
        self._stmt_key_to_id: dict[str, str] = {}
        self._stmt_id_to_key: dict[str, str] = {}
        self._stmt_gmail_key: dict[str, str] = {}
        self._details: dict[str, dict[str, Any]] = {}
        self._line_key_to_ref: dict[str, tuple[str, str]] = {}
        self._line_ref_to_key: dict[tuple[str, str], str] = {}
        self._drafts: dict[str, dict[str, Any]] = {}
        self._edit_state: dict[str, dict[str, Any]] = {}
        self._batch_excluded: dict[str, set[str]] = {}
        self._recent_cache: dict[int, dict[str, Any]] = {}
        self._last_recent_days: int = 50

    def _next_key(self) -> str:
        self._seq += 1
        return str(self._seq)

    def _register_gmail_item(self, item: dict[str, Any]) -> str:
        mid = str(item.get("message_id") or "")
        sid = str(item.get("source_id") or "")
        for k, existing in self._gmail_items.items():
            if existing.get("message_id") == mid and existing.get("source_id") == sid:
                self._gmail_items[k] = item
                return k
        key = self._next_key()
        self._gmail_items[key] = item
        return key

    def _register_statement(self, statement_id: str, *, gmail_key: str | None = None) -> str:
        sid = str(statement_id or "").strip()
        if sid in self._stmt_id_to_key:
            key = self._stmt_id_to_key[sid]
        else:
            key = self._next_key()
            self._stmt_id_to_key[sid] = key
            self._stmt_key_to_id[key] = sid
        if gmail_key:
            self._stmt_gmail_key[sid] = gmail_key
        return key

    def _register_line(self, statement_id: str, line_page_id: str) -> str:
        ref = (statement_id, line_page_id)
        if ref in self._line_ref_to_key:
            return self._line_ref_to_key[ref]
        key = self._next_key()
        self._line_ref_to_key[ref] = key
        self._line_key_to_ref[key] = ref
        return key

    def _register_draft(self, draft: dict[str, Any]) -> str:
        key = self._next_key()
        self._drafts[key] = draft
        # Keep draft cache bounded
        if len(self._drafts) > 100:
            oldest = next(iter(self._drafts))
            self._drafts.pop(oldest, None)
        return key

    def clear_edit_state(self, user_id: str) -> None:
        self._edit_state.pop(str(user_id), None)

    def has_active_edit(self, user_id: str) -> bool:
        st = self._edit_state.get(str(user_id))
        if not st:
            return False
        if time.time() - float(st.get("created_at") or 0) > EDIT_SESSION_TTL_SEC:
            self._edit_state.pop(str(user_id), None)
            return False
        return True

    def _render_or_send(
        self,
        chat_id: int | str,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        edit_message_id: int | None = None,
    ) -> None:
        if edit_message_id is not None and hasattr(self.bot, "edit_message_text"):
            ok = self.bot.edit_message_text(chat_id, edit_message_id, text, reply_markup=reply_markup)
            if ok:
                return
        self.bot.send_message(chat_id, text, reply_markup=reply_markup)

    # ------------------------------------------------------------------
    # Command entry points
    # ------------------------------------------------------------------

    def handle_command(self, chat_id: int | str, user_id: str, text: str) -> None:
        self.clear_edit_state(user_id)
        parts = (text or "").strip().split()
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if arg in ("history", "hist", "歷史"):
            self.send_history_menu(chat_id)
            return
        if arg in ("refresh", "reload", "rescan", "重新整理", "重新掃描"):
            self.send_recent_menu(chat_id, days=self._last_recent_days, force_refresh=True)
            return
        days = 50
        if arg:
            try:
                days = max(1, min(180, int(arg)))
            except ValueError:
                days = 50
        self.send_recent_menu(chat_id, days=days, force_refresh=False)

    def _get_cached_recent_statements(self, *, days: int, runner: Any) -> dict[str, Any] | None:
        """Return cached recent statements from in-memory L1 or SQLite L2 if fresh."""
        runs_map: dict[str, Any] | None = None
        if hasattr(runner, "_get_runs_by_message_id"):
            try:
                runs_map = runner._get_runs_by_message_id()
            except Exception:
                runs_map = None

        cached = self._recent_cache.get(days)
        if cached and (time.time() - float(cached.get("fetched_at") or 0)) <= RECENT_MENU_CACHE_TTL_SEC:
            items = []
            for raw_it in cached.get("items") or []:
                it = dict(raw_it)
                if runs_map is not None:
                    mid = str(it.get("message_id") or "")
                    if mid in runs_map:
                        it["run"] = runs_map[mid]
                    elif mid:
                        it["run"] = None
                items.append(it)
            cached["items"] = items
            return {
                "fetched_at_label": str(cached.get("fetched_at_label") or ""),
                "items": items,
            }

        if hasattr(runner, "get_cached_recent_statements"):
            try:
                l2 = runner.get_cached_recent_statements(days=days, max_age_seconds=RECENT_MENU_CACHE_TTL_SEC)
            except Exception:
                l2 = None
            if isinstance(l2, dict) and isinstance(l2.get("statements"), list):
                fetched_iso = str(l2.get("fetched_at") or "")
                label = fetched_iso[11:16] if len(fetched_iso) >= 16 and fetched_iso[10] == "T" else ""
                items = list(l2["statements"])
                self._recent_cache[days] = {
                    "fetched_at": time.time(),
                    "fetched_at_label": label,
                    "items": items,
                }
                return {"fetched_at_label": label, "items": items}
        return None

    def _sync_recent_item_run(
        self,
        *,
        message_id: str = "",
        statement_id: str = "",
        run: dict[str, Any] | None = None,
        clear_run: bool = False,
        counts: dict[str, int] | None = None,
        status: str | None = None,
    ) -> None:
        """Keep in-memory Gmail items and recent menu cache aligned with latest run status."""
        def _apply(it: dict[str, Any]) -> None:
            it_mid = str(it.get("message_id") or "")
            it_sid = str((it.get("run") or {}).get("statement_id") or "")
            if not it_sid and it.get("notion_existing"):
                it_sid = str((it["notion_existing"][0] or {}).get("statement_id") or "")
            matched = (message_id and it_mid == message_id) or (statement_id and it_sid == statement_id)
            if not matched:
                return
            if clear_run:
                it["run"] = None
                return
            if run is not None:
                it["run"] = dict(run)
                return
            cur_run = dict(it.get("run") or {})
            if statement_id and not cur_run.get("statement_id"):
                cur_run["statement_id"] = statement_id
            if isinstance(counts, dict):
                cur_run["lines_total"] = int(counts.get("lines_total", cur_run.get("lines_total") or 0))
                cur_run["matched"] = int(counts.get("matched", cur_run.get("matched") or 0))
                cur_run["ambiguous"] = int(counts.get("ambiguous", cur_run.get("ambiguous") or 0))
                cur_run["unmatched"] = int(counts.get("unmatched", cur_run.get("unmatched") or 0))
            if status is not None:
                cur_run["status"] = status
            if cur_run:
                it["run"] = cur_run

        for it in self._gmail_items.values():
            _apply(it)
        for bucket in self._recent_cache.values():
            for it in bucket.get("items") or []:
                _apply(it)

    def _send_loading(self, chat_id: int | str, text: str, *, edit_message_id: int | None = None) -> int | None:
        """Show an immediate visible loading state (and clear stale buttons while processing)."""
        if edit_message_id is not None and hasattr(self.bot, "edit_message_text"):
            if self.bot.edit_message_text(chat_id, edit_message_id, text, reply_markup=None):
                return edit_message_id
        res = self.bot.send_message(chat_id, text)
        if isinstance(res, dict):
            mid = (res.get("result") or {}).get("message_id")
            if isinstance(mid, int):
                return mid
        return edit_message_id

    def send_recent_menu(
        self,
        chat_id: int | str,
        *,
        days: int = 50,
        edit_message_id: int | None = None,
        force_refresh: bool = False,
    ) -> None:
        self._last_recent_days = days
        runner = self._runner_factory()
        used_cache = False
        fetched_label = ""
        target_mid = edit_message_id
        stmts: list[dict[str, Any]] | None = None

        if not force_refresh:
            cached = self._get_cached_recent_statements(days=days, runner=runner)
            if cached is not None:
                used_cache = True
                fetched_label = str(cached.get("fetched_at_label") or "")
                stmts = list(cached.get("items") or [])

        if stmts is None:
            self.bot.send_chat_action(chat_id, "typing")
            target_mid = self._send_loading(
                chat_id,
                f"⏳ 正在查詢近 {days} 天 Gmail 信用卡帳單，請稍候…",
                edit_message_id=edit_message_id,
            )
            try:
                stmts = runner.list_recent_statements(days=days)
            except Exception as exc:
                logger.exception("Failed listing recent statements")
                self._render_or_send(chat_id, f"❌ 無法取得近期信用卡帳單：{exc}", edit_message_id=target_mid)
                return
            fetched_label = datetime.now(TAIPEI_TZ).strftime("%H:%M")
            self._recent_cache[days] = {
                "fetched_at": time.time(),
                "fetched_at_label": fetched_label,
                "items": list(stmts or []),
            }

        cc_stmts = [s for s in (stmts or []) if s.get("kind") == "credit_card"]
        cc_stmts.sort(
            key=lambda x: (str(x.get("period") or ""), str(x.get("email_time") or "")),
            reverse=True,
        )

        buttons: list[list[dict[str, str]]] = []
        for item in cc_stmts[:12]:
            gk = self._register_gmail_item(item)
            bank = str(item.get("bank") or item.get("label") or "信用卡")
            period = str(item.get("period") or "")
            run = item.get("run") or {}
            notion_ex = item.get("notion_existing") or []
            if run.get("status") == "completed":
                badge = f"✅ {bank} {period}（已完成）"
            elif run.get("statement_id"):
                pending_cnt = int(run.get("unmatched") or 0) + int(run.get("ambiguous") or 0)
                if pending_cnt == 0 and int(run.get("lines_total") or 0) > 0:
                    badge = f"✅ {bank} {period}（已全對）"
                else:
                    badge = f"📋 {bank} {period}（待處理 {pending_cnt}）"
            elif notion_ex:
                badge = f"📋 {bank} {period}（已匯入）"
            else:
                badge = f"🆕 {bank} {period}（未對帳）"
            buttons.append([{"text": badge, "callback_data": f"cc:g:{gk}"}])

        cache_tag = f"｜快取 {fetched_label}" if used_cache and fetched_label else ""
        if not cc_stmts:
            text = f"💳 近 {days} 天 Gmail 未找到信用卡電子帳單 PDF{cache_tag}。\n可擴大搜尋天數或查看歷史已匯入帳單："
            buttons.append([{"text": "🔍 擴大搜尋近 90 天", "callback_data": "cc:menu:90"}])
        else:
            text = (
                f"💳 近期信用卡帳單（近 {days} 天 Gmail，共 {len(cc_stmts)} 份{cache_tag}）\n"
                "• 🆕 未對帳：點選可執行 PDF 對帳或直接標記已完成\n"
                "• 📋 / ✅ 已處理：點選可直接檢視明細、補記或調整狀態"
            )

        buttons.append(
            [
                {"text": "📚 歷史已匯入帳單", "callback_data": "cc:hist"},
                {"text": "🔄 重新掃描 Gmail", "callback_data": f"cc:menu:{days}:r"},
            ]
        )
        self._render_or_send(
            chat_id,
            text,
            reply_markup={"inline_keyboard": buttons},
            edit_message_id=target_mid,
        )

    def show_gmail_statement_options(
        self,
        chat_id: int | str,
        *,
        gk: str,
        edit_message_id: int | None = None,
        banner: str = "",
    ) -> None:
        item = self._gmail_items.get(gk)
        if not item:
            self._render_or_send(chat_id, "⚠️ 選單已過期，請重新輸入 /cc。", edit_message_id=edit_message_id)
            return

        bank = str(item.get("bank") or item.get("label") or "信用卡")
        period = str(item.get("period") or "")
        filename = str(item.get("filename") or "—")
        run = item.get("run") or {}
        is_completed = run.get("status") == "completed"

        lines_out: list[str] = []
        if banner:
            lines_out.append(banner)
            lines_out.append("")
        lines_out.append(f"💳 {bank} {period} 信用卡帳單")
        lines_out.append(f"• 附件：{filename}")

        buttons: list[list[dict[str, str]]] = []
        if is_completed:
            lines_out.append("• 狀態：✅ 已標記為已完成（未匯入標準對帳明細）")
            lines_out.append("\n如需補跑標準對帳流程或恢復未對帳狀態，可點下方按鈕：")
            buttons.append([{"text": "⚡ 改為解密 PDF 並執行對帳", "callback_data": f"cc:run:{gk}"}])
            buttons.append([{"text": "↩️ 取消已完成標記", "callback_data": f"cc:undone:{gk}"}])
        else:
            lines_out.append("• 狀態：🆕 尚未用標準流程對帳")
            lines_out.append("\n請選擇要執行的操作（若先前已手動核對完畢，可直接標記為已完成）：")
            buttons.append([{"text": "⚡ 解密 PDF 並執行對帳", "callback_data": f"cc:run:{gk}"}])
            buttons.append([{"text": "✅ 標記為已完成（已手動處理）", "callback_data": f"cc:done:{gk}"}])

        buttons.append([{"text": "⬅️ 回近期帳單", "callback_data": f"cc:menu:{self._last_recent_days}"}])
        self._render_or_send(
            chat_id,
            "\n".join(lines_out),
            reply_markup={"inline_keyboard": buttons},
            edit_message_id=edit_message_id,
        )

    def send_history_menu(
        self,
        chat_id: int | str,
        *,
        edit_message_id: int | None = None,
    ) -> None:
        self.bot.send_chat_action(chat_id, "typing")
        target_mid = self._send_loading(
            chat_id,
            "⏳ 正在載入歷史信用卡帳單，請稍候…",
            edit_message_id=edit_message_id,
        )
        try:
            runner = self._runner_factory()
            res = runner.list_credit_card_history()
        except Exception as exc:
            logger.exception("Failed listing credit card history")
            self._render_or_send(chat_id, f"❌ 無法取得歷史帳單：{exc}", edit_message_id=target_mid)
            return

        stmts = res.get("statements") or []
        buttons: list[list[dict[str, str]]] = []
        for s in stmts[:12]:
            sid = str(s.get("statement_id") or "")
            if not sid:
                continue
            sk = self._register_statement(sid)
            bank = str(s.get("bank") or "")
            period = str(s.get("period") or "")
            title = f"{bank} {period}".strip() or str(s.get("title") or sid)
            counts = s.get("counts")
            if s.get("manual_completed") or s.get("run_status") == "completed":
                label = f"✅ {title}（已完成）"
            elif isinstance(counts, dict):
                pending_cnt = int(counts.get("unmatched") or 0) + int(counts.get("ambiguous") or 0)
                if pending_cnt == 0 and int(counts.get("lines_total") or 0) > 0:
                    label = f"✅ {title}（已全對）"
                else:
                    label = f"📋 {title}（待處理 {pending_cnt}）"
            else:
                label = f"📋 {title}"
            buttons.append([{"text": label, "callback_data": f"cc:o:{sk}"}])

        text = (
            f"📚 歷史信用卡帳單（顯示最近 {min(len(stmts), 12)} / 共 {len(stmts)} 份）\n"
            "點選即可檢視明細、重新配對、補記或記繳卡費："
            if stmts
            else "📚 目前尚無已匯入的信用卡帳單紀錄。"
        )
        buttons.append([{"text": "⬅️ 回近期 Gmail 帳單", "callback_data": f"cc:menu:{self._last_recent_days}"}])
        self._render_or_send(
            chat_id,
            text,
            reply_markup={"inline_keyboard": buttons},
            edit_message_id=target_mid,
        )

    # ------------------------------------------------------------------
    # Statement overview & line review
    # ------------------------------------------------------------------

    def _load_details(
        self,
        statement_id: str,
        *,
        force_refresh: bool = True,
        source_id: str | None = None,
        message_id_gmail: str | None = None,
    ) -> dict[str, Any]:
        if not force_refresh and statement_id in self._details:
            return self._details[statement_id]
        runner = self._runner_factory()
        details = runner.get_statement_details(
            statement_id=statement_id,
            fetch_billing_if_missing=bool(source_id and message_id_gmail),
            source_id=source_id,
            message_id=message_id_gmail,
        )
        self._details[statement_id] = details
        return details

    def _actionable_lines(self, details: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            ln
            for ln in (details.get("lines") or [])
            if ln.get("status") in ("proposed", "unmatched")
        ]

    def show_statement_overview(
        self,
        chat_id: int | str,
        *,
        statement_id: str,
        edit_message_id: int | None = None,
        gmail_key: str | None = None,
        source_id: str | None = None,
        message_id_gmail: str | None = None,
        force_refresh: bool = True,
        banner: str = "",
    ) -> None:
        self.bot.send_chat_action(chat_id, "typing")
        sk = self._register_statement(statement_id, gmail_key=gmail_key)
        eff_gk = gmail_key or self._stmt_gmail_key.get(statement_id)
        if eff_gk and (not source_id or not message_id_gmail):
            gitem = self._gmail_items.get(eff_gk) or {}
            source_id = source_id or str(gitem.get("source_id") or "") or None
            message_id_gmail = message_id_gmail or str(gitem.get("message_id") or "") or None

        try:
            details = self._load_details(
                statement_id,
                force_refresh=force_refresh,
                source_id=source_id,
                message_id_gmail=message_id_gmail,
            )
        except Exception as exc:
            logger.exception("Failed loading statement details for %s", statement_id)
            self._render_or_send(chat_id, f"❌ 無法讀取帳單明細：{exc}", edit_message_id=edit_message_id)
            return
        self._sync_recent_item_run(
            message_id=str(details.get("message_id") or message_id_gmail or ""),
            statement_id=statement_id,
            counts=details.get("counts"),
            status="completed" if details.get("manual_completed") else None,
        )

        bank = str(details.get("bank") or "信用卡")
        period = str(details.get("period") or "")
        counts = details.get("counts") or {}
        billing = details.get("billing_summary") or {}
        computed = details.get("computed_totals") or {}
        bill_pay = details.get("bill_payment")

        total_due = billing.get("total_due")
        due_date = billing.get("due_date")
        if total_due is not None:
            amt_line = f"• 本期應繳總額：NT${round(float(total_due)):,}" + (f"（截止 {due_date}）" if due_date else "")
        else:
            net_total = float(computed.get("net_lines_total") or 0.0)
            amt_line = f"• 明細淨額合計：NT${round(net_total):,}"

        if isinstance(bill_pay, dict) and bill_pay.get("amount"):
            pay_line = (
                f"• 繳卡費：✅ 已記 NT${round(float(bill_pay['amount'])):,}"
                f"（{bill_pay.get('date') or ''} {bill_pay.get('payer_account') or ''}）"
            )
        elif total_due is not None and float(total_due) <= 0:
            pay_line = "• 繳卡費：✅ 本期免繳（應繳 NT$0）"
        else:
            pay_line = "• 繳卡費：⏳ 尚未記錄"

        manual_completed = bool(details.get("manual_completed") or details.get("run_status") == "completed")
        actionable = self._actionable_lines(details)
        lines_out: list[str] = []
        if banner:
            lines_out.append(banner)
            lines_out.append("")
        lines_out.extend(
            [
                f"💳 {bank} {period} 帳單對帳總覽",
                amt_line,
                (
                    f"• 明細共 {counts.get('lines_total', 0)} 筆｜"
                    f"✅ 已配 {counts.get('matched', 0)}｜"
                    f"🟡 需確認 {counts.get('ambiguous', 0)}｜"
                    f"🔴 未配 {counts.get('unmatched', 0)}｜"
                    f"🗑️ 忽略 {counts.get('ignored', 0)}"
                ),
                pay_line,
            ]
        )
        if manual_completed:
            lines_out.append("• 狀態：✅ 已手動標記為已完成")

        if actionable:
            lines_out.append(f"\n待處理明細（共 {len(actionable)} 筆）：")
            for idx, ln in enumerate(actionable[:6], start=1):
                icon = "🟡" if ln.get("status") == "proposed" else "🔴"
                dt_short = str(ln.get("date") or "—")[5:] if len(str(ln.get("date") or "")) >= 10 else str(ln.get("date") or "—")
                desc = _truncate(ln.get("suggested_item") or ln.get("description") or "", 22)
                lines_out.append(f"{idx}. {icon} {dt_short} {desc} {format_line_amount(ln)}")
            if len(actionable) > 6:
                lines_out.append(f"…還有 {len(actionable) - 6} 筆")
        else:
            lines_out.append("\n🎉 所有消費明細都已處理完成！")

        buttons: list[list[dict[str, str]]] = []
        if actionable:
            buttons.append(
                [{"text": f"📦 檢視全部＆整批轉記帳（{len(actionable)} 筆）", "callback_data": f"cc:ba:{sk}:0"}]
            )
            buttons.append(
                [{"text": f"📝 逐筆對帳／補記（{len(actionable)} 筆）", "callback_data": f"cc:ls:{sk}:0"}]
            )
        if manual_completed:
            buttons.append([{"text": "↩️ 取消已完成標記", "callback_data": f"cc:sdone:{sk}:0"}])
        elif actionable or int(counts.get("lines_total") or 0) == 0:
            buttons.append([{"text": "✅ 標記此帳單已完成", "callback_data": f"cc:sdone:{sk}:1"}])
        pay_btn_label = "💳 再記繳卡費" if bill_pay else "💳 一鍵記繳卡費"
        buttons.append(
            [
                {"text": "🔁 重新配對", "callback_data": f"cc:rr:{sk}"},
                {"text": pay_btn_label, "callback_data": f"cc:pay:{sk}"},
            ]
        )
        ignored_cnt = int(counts.get("ignored") or 0)
        if ignored_cnt > 0:
            buttons.append([{"text": f"🗑️ 檢視已忽略明細（{ignored_cnt} 筆）", "callback_data": f"cc:iglist:{sk}"}])
        if eff_gk:
            buttons.append([{"text": "⚠️ 強制重匯 PDF", "callback_data": f"cc:rf:{eff_gk}"}])
        buttons.append(
            [
                {"text": "⬅️ 回近期帳單", "callback_data": f"cc:menu:{self._last_recent_days}"},
                {"text": "📚 歷史帳單", "callback_data": "cc:hist"},
            ]
        )

        self._render_or_send(
            chat_id,
            "\n".join(lines_out),
            reply_markup={"inline_keyboard": buttons},
            edit_message_id=edit_message_id,
        )

    def show_line_review(
        self,
        chat_id: int | str,
        *,
        statement_id: str,
        idx: int = 0,
        edit_message_id: int | None = None,
    ) -> None:
        sk = self._register_statement(statement_id)
        details = self._load_details(statement_id, force_refresh=False)
        actionable = self._actionable_lines(details)
        bank = str(details.get("bank") or "信用卡")
        period = str(details.get("period") or "")

        if not actionable:
            self._render_or_send(
                chat_id,
                f"🎉 {bank} {period} 的待確認／未匹配明細都已處理完畢！",
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": "📋 回帳單總覽", "callback_data": f"cc:o:{sk}"},
                            {"text": "💳 記繳卡費", "callback_data": f"cc:pay:{sk}"},
                        ]
                    ]
                },
                edit_message_id=edit_message_id,
            )
            return

        safe_idx = max(0, min(idx, len(actionable) - 1))
        ln = actionable[safe_idx]
        lk = self._register_line(statement_id, _line_page_id(ln))

        status_label = "🟡 需人工確認" if ln.get("status") == "proposed" else "🔴 未匹配"
        lines_out = [
            f"📝 {bank} {period} 明細核對 [{safe_idx + 1}/{len(actionable)}]",
            f"• 狀態：{status_label}",
            f"• 消費日：{ln.get('date') or '—'}｜卡別：{ln.get('payment_method') or '—'}",
            f"• 金額：{format_line_amount(ln)}",
            f"• 帳單摘要：{ln.get('description') or '—'}",
        ]
        if ln.get("invoice_brief"):
            lines_out.append(f"• 發票明細：{ln['invoice_brief']}")

        sugg_item = str(ln.get("suggested_item") or ln.get("description") or "")[:40]
        sugg_cat = str(ln.get("suggested_category") or "家庭/雜項")
        sugg_nec = str(ln.get("suggested_necessity") or "必要日常支出")
        sugg_tx = str(ln.get("suggested_tx_type") or "支出")
        lines_out.append(f"• 建議補記：{sugg_item}｜{sugg_cat}（{sugg_nec} · {sugg_tx}）")

        buttons: list[list[dict[str, str]]] = []
        suggested = ln.get("suggested_ledgers") or []
        if suggested:
            lines_out.append("\n🔗 疑似已有帳目（可一鍵綁定）：")
            for s_idx, sug in enumerate(suggested[:3]):
                s_amt = (
                    f"{sug.get('currency')} {float(sug.get('original_amount') or 0):g}"
                    if str(sug.get("currency") or "TWD").upper() != "TWD"
                    else f"NT${round(float(sug.get('twd_amount') or sug.get('original_amount') or 0)):,}"
                )
                lines_out.append(
                    f"{s_idx + 1}) {sug.get('date') or ''} {_truncate(sug.get('item') or '', 24)} {s_amt}"
                    f"（{sug.get('payment_method') or ''} · {sug.get('match_reason') or ''}）"
                )
                btn_lbl = f"🔗 綁定 #{s_idx + 1}：{_truncate(sug.get('item') or '', 16)} {s_amt}"
                buttons.append([{"text": btn_lbl, "callback_data": f"cc:lk:{lk}:{s_idx}"}])

        buttons.append(
            [{"text": f"✅ 直接轉記帳：{_truncate(sugg_item, 18)}", "callback_data": f"cc:bk:{lk}"}]
        )
        buttons.append(
            [
                {"text": "✏️ 改品項/分類入帳", "callback_data": f"cc:ed:{lk}"},
                {"text": "🗑️ 忽略此筆", "callback_data": f"cc:ig:{lk}"},
            ]
        )

        if len(actionable) > 1:
            nav_row: list[dict[str, str]] = []
            if safe_idx > 0:
                nav_row.append({"text": "⏮️ 上一筆", "callback_data": f"cc:ls:{sk}:{safe_idx - 1}"})
            if safe_idx < len(actionable) - 1:
                nav_row.append({"text": "⏭️ 下一筆", "callback_data": f"cc:ls:{sk}:{safe_idx + 1}"})
            if nav_row:
                buttons.append(nav_row)

        if len(actionable) > 1:
            buttons.append(
                [
                    {"text": "📦 整批檢視", "callback_data": f"cc:ba:{sk}:0"},
                    {"text": "📋 回帳單總覽", "callback_data": f"cc:o:{sk}"},
                ]
            )
        else:
            buttons.append([{"text": "📋 回帳單總覽", "callback_data": f"cc:o:{sk}"}])

        self._render_or_send(
            chat_id,
            "\n".join(lines_out),
            reply_markup={"inline_keyboard": buttons},
            edit_message_id=edit_message_id,
        )

    # ------------------------------------------------------------------
    # Batch preview, per-item toggle & batch booking
    # ------------------------------------------------------------------

    def show_batch_review(
        self,
        chat_id: int | str,
        *,
        statement_id: str,
        page: int = 0,
        edit_message_id: int | None = None,
    ) -> None:
        sk = self._register_statement(statement_id)
        details = self._load_details(statement_id, force_refresh=False)
        actionable = self._actionable_lines(details)
        bank = str(details.get("bank") or "信用卡")
        period = str(details.get("period") or "")

        if not actionable:
            self._batch_excluded.pop(statement_id, None)
            self._render_or_send(
                chat_id,
                f"🎉 {bank} {period} 的待確認／未匹配明細都已處理完畢！",
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": "📋 回帳單總覽", "callback_data": f"cc:o:{sk}"},
                            {"text": "💳 記繳卡費", "callback_data": f"cc:pay:{sk}"},
                        ]
                    ]
                },
                edit_message_id=edit_message_id,
            )
            return

        valid_ids = {_line_page_id(ln) for ln in actionable}
        excluded = self._batch_excluded.setdefault(statement_id, set())
        excluded.intersection_update(valid_ids)

        selected = [ln for ln in actionable if _line_page_id(ln) not in excluded]
        selected_sum = sum(float(ln.get("twd_amount") or 0.0) for ln in selected)

        # Single page when <= 10 items; otherwise paginate at 8 items/page
        page_size = 10 if len(actionable) <= 10 else 8
        total_pages = max(1, (len(actionable) + page_size - 1) // page_size)
        safe_page = max(0, min(page, total_pages - 1))
        start = safe_page * page_size
        page_items = actionable[start : start + page_size]

        page_tag = f"（第 {safe_page + 1}/{total_pages} 頁）" if total_pages > 1 else ""
        lines_out = [
            f"📦 {bank} {period} 整批轉記帳檢視{page_tag}",
            f"• 已勾選：{len(selected)}/{len(actionable)} 筆｜合計 NT${round(selected_sum):,}",
            "點下方項目按鈕可單筆取消／恢復勾選，確認後按「確認全數轉記帳」：",
            "",
        ]

        buttons: list[list[dict[str, str]]] = []
        for offset, ln in enumerate(page_items):
            num = start + offset + 1
            lid = _line_page_id(ln)
            lk = self._register_line(statement_id, lid)
            is_checked = lid not in excluded
            mark = "✅" if is_checked else "⬜"
            dt_raw = str(ln.get("date") or "—")
            dt_short = dt_raw[5:] if len(dt_raw) >= 10 else dt_raw
            item_name = _truncate(str(ln.get("suggested_item") or ln.get("description") or ""), 20)
            cat = str(ln.get("suggested_category") or "家庭/雜項")
            tx_t = str(ln.get("suggested_tx_type") or "支出")
            pay = str(ln.get("payment_method") or details.get("default_target_card") or "—")
            amt_s = format_line_amount(ln)
            dup_hint = " ⚠️疑似已有帳目" if (ln.get("status") == "proposed" or ln.get("suggested_ledgers")) else ""
            skip_hint = "（已取消）" if not is_checked else ""
            lines_out.append(
                f"{num}. {mark} {dt_short} {item_name}｜{amt_s}｜{cat}（{tx_t}·{pay}）{dup_hint}{skip_hint}"
            )
            btn_label = (
                f"✅ #{num} {_truncate(item_name, 14)} {amt_s}"
                if is_checked
                else f"⬜ #{num} {_truncate(item_name, 12)}（已取消）"
            )
            buttons.append([{"text": btn_label, "callback_data": f"cc:bt:{sk}:{safe_page}:{lk}"}])

        if len(actionable) > 1:
            buttons.append(
                [
                    {"text": "☑️ 全選", "callback_data": f"cc:bsel:{sk}:{safe_page}:all"},
                    {"text": "⬜ 全取消", "callback_data": f"cc:bsel:{sk}:{safe_page}:none"},
                ]
            )

        if total_pages > 1:
            nav_row: list[dict[str, str]] = []
            if safe_page > 0:
                nav_row.append({"text": "◀️ 上一頁", "callback_data": f"cc:ba:{sk}:{safe_page - 1}"})
            if safe_page < total_pages - 1:
                nav_row.append({"text": "▶️ 下一頁", "callback_data": f"cc:ba:{sk}:{safe_page + 1}"})
            if nav_row:
                buttons.append(nav_row)

        if selected:
            buttons.append(
                [{"text": f"✅ 確認全數轉記帳（{len(selected)} 筆）", "callback_data": f"cc:bgo:{sk}"}]
            )

        buttons.append(
            [
                {"text": "📝 改為逐筆處理", "callback_data": f"cc:ls:{sk}:0"},
                {"text": "📋 回帳單總覽", "callback_data": f"cc:o:{sk}"},
            ]
        )

        self._render_or_send(
            chat_id,
            "\n".join(lines_out),
            reply_markup={"inline_keyboard": buttons},
            edit_message_id=edit_message_id,
        )

    def _execute_batch_book(
        self,
        *,
        cb_id: str,
        chat_id: int | str,
        user_id: str,
        statement_id: str,
        edit_message_id: int | None,
    ) -> None:
        sk = self._register_statement(statement_id)
        details = self._load_details(statement_id, force_refresh=False)
        actionable = self._actionable_lines(details)
        excluded = self._batch_excluded.get(statement_id) or set()
        selected = [ln for ln in actionable if _line_page_id(ln) not in excluded]
        bank = str(details.get("bank") or "信用卡")
        period = str(details.get("period") or "")

        if not selected:
            self.bot.answer_callback(cb_id, "目前沒有勾選任何項目")
            return

        total = len(selected)
        self.bot.answer_callback(cb_id, f"開始整批轉記帳 {total} 筆…")
        target_mid = self._send_loading(
            chat_id,
            f"⏳ 正在批次轉記帳並匹配 Notion（0/{total} 筆），請稍候…",
            edit_message_id=edit_message_id,
        )

        runner = self._runner_factory()
        ok_lines: list[str] = []
        failed_lines: list[str] = []
        all_tx_ids: list[str] = []
        ok_sum = 0.0

        for idx, ln in enumerate(selected, start=1):
            lid = _line_page_id(ln)
            sugg_item = str(ln.get("suggested_item") or ln.get("description") or "")[:40]
            sugg_cat = str(ln.get("suggested_category") or "家庭/雜項")
            sugg_pay = str(ln.get("payment_method") or details.get("default_target_card") or "N/A")
            sugg_nec = str(ln.get("suggested_necessity") or "必要日常支出")
            sugg_tx = str(ln.get("suggested_tx_type") or "") or None

            if total >= 4 and (idx == 1 or idx % 2 == 0):
                self._send_loading(
                    chat_id,
                    f"⏳ 正在批次轉記帳並匹配 Notion（{idx}/{total}：{_truncate(sugg_item, 18)}）…",
                    edit_message_id=target_mid,
                )

            try:
                res = runner.book_statement_line(
                    line_page_id=lid,
                    item=sugg_item,
                    category=sugg_cat,
                    payment_method=sugg_pay,
                    necessity=sugg_nec,
                    project="日常",
                    tx_type=sugg_tx,
                    statement_id=statement_id,
                    statement_page_id=details.get("statement_page_id"),
                    candidate_id=ln.get("candidate_id"),
                    user_id=user_id,
                )
            except Exception as exc:
                logger.exception("Batch book_statement_line raised for sid=%s line=%s", statement_id, lid)
                res = {"status": "error", "message": str(exc)}

            dt_raw = str(ln.get("date") or "—")
            dt_short = dt_raw[5:] if len(dt_raw) >= 10 else dt_raw
            if res.get("status") == "ok":
                self._update_cached_line_status(statement_id, lid, "matched", res.get("counts"))
                ok_sum += float(ln.get("twd_amount") or 0.0)
                ok_lines.append(f"{len(ok_lines) + 1}. {dt_short} {_truncate(sugg_item, 20)} {format_line_amount(ln)}（{sugg_cat}）")
                for tid in res.get("transaction_ids") or []:
                    if tid:
                        all_tx_ids.append(str(tid))
            else:
                err_msg = str(res.get("message") or "未知錯誤")
                logger.warning("Batch book failed sid=%s line=%s item=%r err=%s", statement_id, lid, sugg_item, err_msg)
                failed_lines.append(f"• {dt_short} {_truncate(sugg_item, 18)}：{err_msg}")

        # Persist full batch transaction_ids so 1-tap undo can revert the entire batch
        if user_id and all_tx_ids:
            try:
                KVStore().set(
                    _ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id),
                    {"transaction_ids": all_tx_ids},
                    ttl=1800,
                )
            except Exception as exc:
                logger.warning("Failed storing batch undo tx_ids: %s", exc)

        remaining = self._actionable_lines(details)
        out_lines = [
            f"✅ 整批轉記帳完成｜{bank} {period}",
            f"• 成功入帳並匹配：{len(ok_lines)}/{total} 筆（合計 NT${round(ok_sum):,}）",
        ]
        if failed_lines:
            out_lines.append(f"• 失敗：{len(failed_lines)} 筆")
        if remaining:
            out_lines.append(f"• 剩餘未處理（含先前取消勾選）：{len(remaining)} 筆")

        if ok_lines:
            out_lines.append("\n已入帳明細：")
            out_lines.extend(ok_lines[:15])
            if len(ok_lines) > 15:
                out_lines.append(f"…等共 {len(ok_lines)} 筆")

        if failed_lines:
            out_lines.append("\n❌ 失敗明細：")
            out_lines.extend(failed_lines[:8])

        buttons: list[list[dict[str, str]]] = []
        if all_tx_ids:
            buttons.append([{"text": f"↩️ 撤銷這批（{len(all_tx_ids)} 筆）", "callback_data": "undo_last"}])
        if remaining:
            buttons.append(
                [
                    {"text": f"📝 處理剩餘 {len(remaining)} 筆", "callback_data": f"cc:ls:{sk}:0"},
                    {"text": "📦 再檢視剩餘整批", "callback_data": f"cc:ba:{sk}:0"},
                ]
            )
            buttons.append([{"text": "📋 回帳單總覽", "callback_data": f"cc:o:{sk}"}])
        else:
            buttons.append(
                [
                    {"text": "💳 一鍵記繳卡費", "callback_data": f"cc:pay:{sk}"},
                    {"text": "📋 回帳單總覽", "callback_data": f"cc:o:{sk}"},
                ]
            )

        self._render_or_send(
            chat_id,
            "\n".join(out_lines),
            reply_markup={"inline_keyboard": buttons},
            edit_message_id=target_mid,
        )

    def _find_line_in_details(self, statement_id: str, line_page_id: str) -> tuple[dict[str, Any], dict[str, Any] | None, int]:
        details = self._load_details(statement_id, force_refresh=False)
        actionable = self._actionable_lines(details)
        actionable_idx = 0
        for i, ln in enumerate(actionable):
            if _line_page_id(ln) == str(line_page_id):
                actionable_idx = i
                return details, ln, actionable_idx
        for ln in details.get("lines") or []:
            if _line_page_id(ln) == str(line_page_id):
                return details, ln, 0
        return details, None, 0

    def _update_cached_line_status(
        self,
        statement_id: str,
        line_page_id: str,
        new_status: str,
        new_counts: dict[str, int] | None = None,
    ) -> None:
        details = self._details.get(statement_id)
        if not details:
            return
        for ln in details.get("lines") or []:
            if _line_page_id(ln) == str(line_page_id):
                ln["status"] = new_status
                break
        if isinstance(new_counts, dict):
            details["counts"] = new_counts
        else:
            lines = details.get("lines") or []
            details["counts"] = {
                "lines_total": len(lines),
                "matched": sum(1 for x in lines if x.get("status") == "matched"),
                "ambiguous": sum(1 for x in lines if x.get("status") == "proposed"),
                "unmatched": sum(1 for x in lines if x.get("status") == "unmatched"),
                "ignored": sum(1 for x in lines if x.get("status") == "ignored"),
            }
        self._sync_recent_item_run(statement_id=statement_id, counts=details.get("counts"))

    # ------------------------------------------------------------------
    # Ignored lines list & reopen
    # ------------------------------------------------------------------

    def show_ignored_lines(
        self,
        chat_id: int | str,
        *,
        statement_id: str,
        edit_message_id: int | None = None,
    ) -> None:
        sk = self._register_statement(statement_id)
        details = self._load_details(statement_id, force_refresh=False)
        ignored = [ln for ln in (details.get("lines") or []) if ln.get("status") == "ignored"]
        bank = str(details.get("bank") or "信用卡")
        period = str(details.get("period") or "")

        if not ignored:
            self._render_or_send(
                chat_id,
                f"🗑️ {bank} {period} 目前沒有已忽略的明細。",
                reply_markup={"inline_keyboard": [[{"text": "📋 回帳單總覽", "callback_data": f"cc:o:{sk}"}]]},
                edit_message_id=edit_message_id,
            )
            return

        lines_out = [f"🗑️ {bank} {period} 已忽略明細（共 {len(ignored)} 筆）："]
        buttons: list[list[dict[str, str]]] = []
        for idx, ln in enumerate(ignored[:8], start=1):
            lk = self._register_line(statement_id, _line_page_id(ln))
            desc = _truncate(ln.get("description") or "", 22)
            lines_out.append(f"{idx}. {ln.get('date') or '—'} {desc} {format_line_amount(ln)}")
            buttons.append([{"text": f"↩️ 恢復 #{idx}：{_truncate(desc, 16)}", "callback_data": f"cc:ro:{lk}"}])
        buttons.append([{"text": "📋 回帳單總覽", "callback_data": f"cc:o:{sk}"}])
        self._render_or_send(
            chat_id,
            "\n".join(lines_out),
            reply_markup={"inline_keyboard": buttons},
            edit_message_id=edit_message_id,
        )

    # ------------------------------------------------------------------
    # Bill payment menu
    # ------------------------------------------------------------------

    def _default_bill_amount(self, details: dict[str, Any]) -> float:
        billing = details.get("billing_summary") or {}
        if billing.get("total_due") is not None:
            return round(float(billing["total_due"]), 2)
        computed = details.get("computed_totals") or {}
        return round(float(computed.get("net_lines_total") or 0.0), 2)

    def show_pay_bill_menu(
        self,
        chat_id: int | str,
        *,
        statement_id: str,
        edit_message_id: int | None = None,
    ) -> None:
        sk = self._register_statement(statement_id)
        details = self._load_details(statement_id, force_refresh=False)
        bank = str(details.get("bank") or "信用卡")
        period = str(details.get("period") or "")
        target_card = str(details.get("default_target_card") or bank)
        amt = self._default_bill_amount(details)
        billing = details.get("billing_summary") or {}
        due_date = billing.get("due_date")
        today_s = datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d")

        lines_out = [
            f"💳 記錄繳卡費（雙分錄）｜{bank} {period}",
            f"• 入帳卡片：{target_card}",
            f"• 建議金額：NT${round(amt):,}" + (f"（帳單截止 {due_date}）" if due_date else "（依明細合計）"),
            f"• 預設日期：{today_s}",
            "",
            "請選擇扣款帳戶直接入帳，或點選自訂金額／日期：",
        ]

        buttons: list[list[dict[str, str]]] = []
        if amt > 0:
            for p_idx, payer in enumerate(DEFAULT_PAYER_ACCOUNTS):
                buttons.append(
                    [
                        {
                            "text": f"✅ 用 {payer} 繳 NT${round(amt):,}",
                            "callback_data": f"cc:paygo:{sk}:{p_idx}",
                        }
                    ]
                )
        buttons.append([{"text": "✏️ 自訂金額／日期／扣款帳戶", "callback_data": f"cc:payc:{sk}"}])
        buttons.append([{"text": "⬅️ 回帳單總覽", "callback_data": f"cc:o:{sk}"}])

        self._render_or_send(
            chat_id,
            "\n".join(lines_out),
            reply_markup={"inline_keyboard": buttons},
            edit_message_id=edit_message_id,
        )

    # ------------------------------------------------------------------
    # Interactive text reply handler (edit_line / custom_pay)
    # ------------------------------------------------------------------

    def handle_text_input(self, chat_id: int | str, user_id: str, text: str) -> bool:
        """Consume user text when an interactive CC edit session is active. Returns True if handled."""
        if not self.has_active_edit(user_id):
            return False
        st = self._edit_state.get(str(user_id)) or {}
        cleaned = (text or "").strip()
        if cleaned.lower() in _CANCEL_WORDS:
            self.clear_edit_state(user_id)
            self.bot.send_message(chat_id, "已取消編輯。")
            return True

        mode = st.get("mode")
        logger.info("CC text input user=%s mode=%s text=%r", user_id, mode, cleaned[:80])
        if mode == "edit_line":
            self._handle_edit_line_text(chat_id, user_id, st, cleaned)
            return True
        if mode == "custom_pay":
            self._handle_custom_pay_text(chat_id, user_id, st, cleaned)
            return True
        return False

    def _handle_edit_line_text(
        self,
        chat_id: int | str,
        user_id: str,
        st: dict[str, Any],
        text: str,
    ) -> None:
        self.bot.send_chat_action(chat_id, "typing")
        sid = str(st["statement_id"])
        line_page_id = str(st["line_page_id"])
        lk = str(st["line_key"])
        idx = int(st.get("idx") or 0)
        sk = self._register_statement(sid)

        details, ln, _ = self._find_line_in_details(sid, line_page_id)
        if not ln:
            self.clear_edit_state(user_id)
            self.bot.send_message(chat_id, "⚠️ 找不到該筆明細，請重新 /cc。")
            return

        parsed = parse_cc_edit_input(text)
        item_text = parsed.get("item_text") or str(ln.get("suggested_item") or ln.get("description") or "")

        # Base values from existing suggestion
        item = item_text[:40] or str(ln.get("suggested_item") or ln.get("description") or "")[:40]
        category = str(ln.get("suggested_category") or "家庭/雜項")
        necessity = str(ln.get("suggested_necessity") or "必要日常支出")
        project = "日常"
        tx_type = str(ln.get("suggested_tx_type") or "支出")
        payment_method = str(ln.get("payment_method") or details.get("default_target_card") or "N/A")
        detail = f"帳單核對轉記帳：{str(ln.get('description') or '')[:80]}"
        reason = ""

        # AI inference when user gave item description and didn't specify all fields manually
        loading_mid: int | None = None
        if parsed.get("item_text") and not parsed.get("category"):
            loading_mid = self._send_loading(chat_id, "⏳ 正在分析品項並推斷分類與專案…")
            try:
                scanner = self._scanner_factory()
                ai_res = scanner.suggest_fields_for_context(
                    item_text=parsed["item_text"],
                    date_str=str(ln.get("date") or ""),
                    currency=str(ln.get("currency") or "TWD"),
                    original_amount=float(
                        ln["foreign_amount"]
                        if str(ln.get("currency") or "TWD").upper() != "TWD" and ln.get("foreign_amount") is not None
                        else (ln.get("twd_amount") or 0.0)
                    ),
                    current_payment=payment_method,
                    raw_item=str(ln.get("suggested_item") or ln.get("description") or ""),
                    raw_detail=str(ln.get("invoice_brief") or ln.get("description") or ""),
                    raw_subject=f"{details.get('bank') or ''} {details.get('period') or ''} 信用卡帳單",
                    fallback_category=category,
                )
                if ai_res.get("status") == "ok" and isinstance(ai_res.get("suggestion"), dict):
                    sg = ai_res["suggestion"]
                    item = str(sg.get("item") or item)
                    category = str(sg.get("category") or category)
                    necessity = str(sg.get("necessity") or necessity)
                    project = str(sg.get("project") or project)
                    tx_type = str(sg.get("tx_type") or tx_type)
                    if sg.get("payment_method") and payment_method in ("", "N/A"):
                        payment_method = str(sg["payment_method"])
                    reason = str(sg.get("reason") or "")
            except Exception as exc:
                logger.warning("AI suggestion during CC line edit failed: %s", exc)

        # Apply explicit field overrides deterministically
        allowed_cats = _load_allowed_categories()
        if parsed.get("category"):
            raw_c = parsed["category"]
            if raw_c in allowed_cats:
                category = raw_c
            else:
                try:
                    resolved = resolve_category_input(raw_c, original_category=None)
                except ValueError as exc:
                    logger.warning("CC edit_line invalid category=%r input=%r err=%s", raw_c, text, exc)
                    sugs = [
                        c
                        for c in _suggest_categories(raw_c, allowed_categories(), limit=5)
                        if c in allowed_cats
                    ]
                    btns: list[list[dict[str, str]]] = []
                    if sugs:
                        pdk = self._register_draft(
                            {
                                "kind": "pick_cat",
                                "statement_id": sid,
                                "line_page_id": line_page_id,
                                "line_key": lk,
                                "idx": idx,
                                "item_text": parsed.get("item_text") or "",
                                "project": parsed.get("project") or "",
                                "payment_method": parsed.get("payment_method") or "",
                                "necessity": parsed.get("necessity") or "",
                                "tx_type": parsed.get("tx_type") or "",
                                "detail": parsed.get("detail") or "",
                                "suggestions": sugs,
                            }
                        )
                        for s_idx, cat_opt in enumerate(sugs):
                            btns.append([{"text": f"🏷️ 改用「{cat_opt}」", "callback_data": f"cc:pcat:{pdk}:{s_idx}"}])
                    btns.append([{"text": "❌ 取消編輯", "callback_data": "cc:xedit"}])
                    self._render_or_send(
                        chat_id,
                        (
                            f"⚠️ 分類「{raw_c}」不在 Notion 清單中。\n"
                            "可直接點下方相近分類，或重新輸入（例：分類:收入/回饋金、分類:折抵/回饋）："
                        ),
                        reply_markup={"inline_keyboard": btns},
                        edit_message_id=loading_mid,
                    )
                    return
                if resolved:
                    category = resolved
        if parsed.get("project"):
            project = parsed["project"]
        if parsed.get("payment_method"):
            norm_p = normalize_payment_method(parsed["payment_method"])
            if norm_p and norm_p != "N/A":
                payment_method = norm_p
        if parsed.get("tx_type") in ("支出", "收入", "轉帳", "提款"):
            tx_type = parsed["tx_type"]
        elif parsed.get("category"):
            if category == "系統/提款":
                tx_type = "提款"
            elif category in ("系統/轉帳", "系統/換匯", "系統/繳卡費"):
                tx_type = "轉帳"
            elif category.startswith("收入/"):
                tx_type = "收入"
            else:
                tx_type = "支出"
        if parsed.get("necessity") and is_allowed_necessity(parsed["necessity"]):
            necessity = parsed["necessity"]
        if tx_type != "支出":
            necessity = "N/A"
        elif not is_allowed_necessity(necessity):
            necessity = "必要日常支出"
        if parsed.get("detail"):
            detail = parsed["detail"]

        self.clear_edit_state(user_id)
        dk = self._register_draft(
            {
                "kind": "book_line",
                "statement_id": sid,
                "statement_page_id": details.get("statement_page_id"),
                "line_page_id": line_page_id,
                "candidate_id": ln.get("candidate_id"),
                "idx": idx,
                "item": item,
                "category": category,
                "payment_method": payment_method,
                "necessity": necessity,
                "project": project,
                "tx_type": tx_type,
                "detail": detail,
            }
        )

        lines_out = [
            f"📝 確認補記內容（{details.get('bank') or ''} {details.get('period') or ''}）",
            f"• 日期：{ln.get('date') or '—'}｜金額：{format_line_amount(ln)}",
            f"• 品項：{item}",
            f"• 分類：{category}｜必要性：{necessity}",
            f"• 付款：{payment_method}｜專案：{project}｜類型：{tx_type}",
        ]
        if reason:
            lines_out.append(f"• AI 依據：{reason}")

        self._render_or_send(
            chat_id,
            "\n".join(lines_out),
            reply_markup={
                "inline_keyboard": [
                    [{"text": "✅ 確認入帳並匹配", "callback_data": f"cc:dc:{dk}"}],
                    [
                        {"text": "✏️ 重新修改", "callback_data": f"cc:ed:{lk}"},
                        {"text": "❌ 取消返回明細", "callback_data": f"cc:ls:{sk}:{idx}"},
                    ],
                ]
            },
            edit_message_id=loading_mid,
        )

    def _handle_custom_pay_text(
        self,
        chat_id: int | str,
        user_id: str,
        st: dict[str, Any],
        text: str,
    ) -> None:
        sid = str(st["statement_id"])
        sk = self._register_statement(sid)
        details = self._load_details(sid, force_refresh=False)
        parsed = parse_cc_pay_input(
            text,
            default_amount=self._default_bill_amount(details),
            default_payer="合庫",
        )
        if parsed.get("status") != "ok":
            self.bot.send_message(
                chat_id,
                f"⚠️ {parsed.get('message')}\n（或輸入「取消」結束）",
            )
            return

        self.clear_edit_state(user_id)
        target_card = str(details.get("default_target_card") or details.get("bank") or "")
        dk = self._register_draft(
            {
                "kind": "pay_bill",
                "statement_id": sid,
                "amount": parsed["amount"],
                "date": parsed["date"],
                "payer_account": parsed["payer_account"],
                "target_card": target_card,
                "bank": details.get("bank"),
                "period": details.get("period"),
            }
        )
        self.bot.send_message(
            chat_id,
            (
                f"💳 確認記繳卡費（雙分錄）\n"
                f"• 帳單：{details.get('bank') or ''} {details.get('period') or ''}\n"
                f"• 路徑：{parsed['payer_account']} → {target_card}\n"
                f"• 金額：NT${round(float(parsed['amount'])):,}\n"
                f"• 日期：{parsed['date']}"
            ),
            reply_markup={
                "inline_keyboard": [
                    [{"text": "✅ 確認寫入繳卡費", "callback_data": f"cc:paydc:{dk}"}],
                    [
                        {"text": "✏️ 重新輸入", "callback_data": f"cc:payc:{sk}"},
                        {"text": "❌ 取消", "callback_data": f"cc:o:{sk}"},
                    ],
                ]
            },
        )

    # ------------------------------------------------------------------
    # Callback router (`cc:*`)
    # ------------------------------------------------------------------

    def handle_callback(
        self,
        *,
        cb_id: str,
        chat_id: int | str,
        user_id: str,
        message_id: int | None,
        data: str,
    ) -> None:
        try:
            self._dispatch_callback(
                cb_id=cb_id,
                chat_id=chat_id,
                user_id=user_id,
                message_id=message_id,
                data=data,
            )
        except Exception as exc:
            logger.exception("Unhandled error in CC callback data=%s", data)
            self.bot.answer_callback(cb_id, "操作失敗")
            self.bot.send_message(chat_id, f"❌ 操作發生錯誤：{exc}")

    def _dispatch_callback(
        self,
        *,
        cb_id: str,
        chat_id: int | str,
        user_id: str,
        message_id: int | None,
        data: str,
    ) -> None:
        logger.info("CC callback user=%s data=%s", user_id, data)
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""

        if action == "xedit":
            self.clear_edit_state(user_id)
            self.bot.answer_callback(cb_id, "已取消編輯")
            self.bot.send_message(chat_id, "已取消編輯。")
            return

        if action == "menu":
            days = self._last_recent_days
            if len(parts) > 2:
                try:
                    days = max(1, min(180, int(parts[2])))
                except ValueError:
                    days = self._last_recent_days
            force_refresh = len(parts) > 3 and parts[3] == "r"
            self.bot.answer_callback(cb_id, "重新掃描 Gmail 中…" if force_refresh else "")
            self.send_recent_menu(chat_id, days=days, edit_message_id=message_id, force_refresh=force_refresh)
            return

        if action == "hist":
            self.bot.answer_callback(cb_id, "載入歷史帳單…")
            self.send_history_menu(chat_id, edit_message_id=message_id)
            return

        if action == "g":
            gk = parts[2] if len(parts) > 2 else ""
            item = self._gmail_items.get(gk)
            if not item:
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return
            existing_sid = str((item.get("run") or {}).get("statement_id") or "")
            if not existing_sid and item.get("notion_existing"):
                existing_sid = str((item["notion_existing"][0] or {}).get("statement_id") or "")
            if existing_sid:
                self.bot.answer_callback(cb_id, "載入帳單明細…")
                self._send_loading(
                    chat_id,
                    f"⏳ 正在從 Notion 載入「{item.get('bank') or '信用卡'} {item.get('period') or ''}」明細與對帳建議…",
                    edit_message_id=message_id,
                )
                self.show_statement_overview(
                    chat_id,
                    statement_id=existing_sid,
                    edit_message_id=message_id,
                    gmail_key=gk,
                    source_id=str(item.get("source_id") or ""),
                    message_id_gmail=str(item.get("message_id") or ""),
                    force_refresh=True,
                )
                return
            self.bot.answer_callback(cb_id)
            self.show_gmail_statement_options(chat_id, gk=gk, edit_message_id=message_id)
            return

        if action == "done":
            gk = parts[2] if len(parts) > 2 else ""
            item = self._gmail_items.get(gk)
            if not item:
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return
            runner = self._runner_factory()
            res = runner.mark_statement_completed(
                source_id=str(item.get("source_id") or ""),
                message_id=str(item.get("message_id") or ""),
                bank=str(item.get("bank") or ""),
                period=str(item.get("period") or ""),
                filename=str(item.get("filename") or ""),
                kind=str(item.get("kind") or "credit_card"),
            )
            run_obj = res.get("run") or {
                "message_id": str(item.get("message_id") or ""),
                "source_id": str(item.get("source_id") or ""),
                "bank": str(item.get("bank") or ""),
                "period": str(item.get("period") or ""),
                "status": "completed",
                "statement_id": "",
            }
            self._sync_recent_item_run(message_id=str(item.get("message_id") or ""), run=run_obj)
            self.bot.answer_callback(cb_id, "已標記為已完成")
            self.show_gmail_statement_options(
                chat_id,
                gk=gk,
                edit_message_id=message_id,
                banner=str(res.get("message") or "✅ 已標記為已完成"),
            )
            return

        if action == "undone":
            gk = parts[2] if len(parts) > 2 else ""
            item = self._gmail_items.get(gk)
            if not item:
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return
            runner = self._runner_factory()
            res = runner.unmark_statement_completed(
                message_id=str(item.get("message_id") or ""),
                statement_id=str((item.get("run") or {}).get("statement_id") or ""),
            )
            if res.get("run"):
                self._sync_recent_item_run(message_id=str(item.get("message_id") or ""), run=res["run"])
            else:
                self._sync_recent_item_run(message_id=str(item.get("message_id") or ""), clear_run=True)
            self.bot.answer_callback(cb_id, "已取消已完成標記")
            self.show_gmail_statement_options(
                chat_id,
                gk=gk,
                edit_message_id=message_id,
                banner=str(res.get("message") or "↩️ 已取消已完成標記"),
            )
            return

        if action == "sdone":
            sk = parts[2] if len(parts) > 2 else ""
            flag = parts[3] if len(parts) > 3 else "1"
            sid = self._stmt_key_to_id.get(sk)
            if not sid:
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return
            details = self._load_details(sid, force_refresh=False)
            runner = self._runner_factory()
            if flag == "1":
                res = runner.mark_statement_completed(
                    source_id=str(details.get("source_id") or ""),
                    message_id=str(details.get("message_id") or ""),
                    bank=str(details.get("bank") or ""),
                    period=str(details.get("period") or ""),
                    filename=str(details.get("filename") or ""),
                    statement_id=sid,
                )
                details["run_status"] = "completed"
                details["manual_completed"] = True
                self._sync_recent_item_run(
                    message_id=str(details.get("message_id") or ""),
                    statement_id=sid,
                    status="completed",
                )
                self.bot.answer_callback(cb_id, "已標記為已完成")
                banner = str(res.get("message") or "✅ 已標記此帳單已完成")
            else:
                res = runner.unmark_statement_completed(
                    message_id=str(details.get("message_id") or ""),
                    statement_id=sid,
                )
                details["run_status"] = "ok"
                details["manual_completed"] = False
                self._sync_recent_item_run(
                    message_id=str(details.get("message_id") or ""),
                    statement_id=sid,
                    status="ok",
                )
                self.bot.answer_callback(cb_id, "已取消已完成標記")
                banner = str(res.get("message") or "↩️ 已取消已完成標記")
            self.show_statement_overview(
                chat_id,
                statement_id=sid,
                edit_message_id=message_id,
                force_refresh=False,
                banner=banner,
            )
            return

        if action in ("run", "rf"):
            gk = parts[2] if len(parts) > 2 else ""
            item = self._gmail_items.get(gk)
            if not item:
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return

            force = action == "rf"
            self.bot.answer_callback(cb_id, "開始解密並對帳…")
            label = str(item.get("label") or item.get("bank") or "信用卡")
            period = str(item.get("period") or "")
            self._render_or_send(
                chat_id,
                f"⏳ 正在下載並解密「{label} {period}」PDF，執行自動對帳中，請稍候約 15～30 秒…",
                edit_message_id=message_id,
            )
            self.bot.send_chat_action(chat_id, "typing")
            try:
                runner = self._runner_factory()
                res = runner.process_statement(
                    source_id=str(item["source_id"]),
                    message_id=str(item["message_id"]),
                    user_id=user_id,
                    notify_telegram=False,
                    dry_run=False,
                    force=force,
                )
            except Exception as exc:
                logger.exception("Statement processing failed")
                self._render_or_send(
                    chat_id,
                    f"❌ 對帳過程發生錯誤：{exc}",
                    reply_markup={"inline_keyboard": [[{"text": "⬅️ 回帳單清單", "callback_data": f"cc:menu:{self._last_recent_days}"}]]},
                    edit_message_id=message_id,
                )
                return

            status = res.get("status")
            if status == "already_exists":
                ex_rows = res.get("existing_statements") or []
                first_sid = str((ex_rows[0] or {}).get("statement_id") or "") if ex_rows else ""
                btns: list[list[dict[str, str]]] = []
                if first_sid:
                    sk = self._register_statement(first_sid, gmail_key=gk)
                    btns.append([{"text": "📋 檢視既有帳單明細", "callback_data": f"cc:o:{sk}"}])
                btns.append([{"text": "⚠️ 強制重新匯入對帳", "callback_data": f"cc:rf:{gk}"}])
                btns.append([{"text": "⬅️ 回帳單清單", "callback_data": f"cc:menu:{self._last_recent_days}"}])
                self._render_or_send(
                    chat_id,
                    str(res.get("message") or "⚠️ Notion 已有同期帳單紀錄。"),
                    reply_markup={"inline_keyboard": btns},
                    edit_message_id=message_id,
                )
                return

            if status != "ok":
                self._render_or_send(
                    chat_id,
                    f"❌ 對帳失敗：{res.get('message') or '未知錯誤'}",
                    reply_markup={"inline_keyboard": [[{"text": "⬅️ 回帳單清單", "callback_data": f"cc:menu:{self._last_recent_days}"}]]},
                    edit_message_id=message_id,
                )
                return

            sid = str(res.get("statement_id") or "")
            new_run = {
                "statement_id": sid,
                "status": "ok",
                "lines_total": res.get("lines_total", 0),
                "matched": res.get("matched", 0),
                "ambiguous": res.get("ambiguous", 0),
                "unmatched": res.get("unmatched", 0),
            }
            self._sync_recent_item_run(message_id=str(item.get("message_id") or ""), statement_id=sid, run=new_run)
            self.show_statement_overview(
                chat_id,
                statement_id=sid,
                edit_message_id=message_id,
                gmail_key=gk,
                source_id=str(item.get("source_id") or ""),
                message_id_gmail=str(item.get("message_id") or ""),
                force_refresh=True,
                banner="✅ PDF 解密與自動對帳完成！",
            )
            return

        if action == "o":
            sk = parts[2] if len(parts) > 2 else ""
            sid = self._stmt_key_to_id.get(sk)
            if not sid:
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return
            self.bot.answer_callback(cb_id, "載入總覽…")
            self._send_loading(chat_id, "⏳ 正在同步 Notion 帳單明細，請稍候…", edit_message_id=message_id)
            self.show_statement_overview(chat_id, statement_id=sid, edit_message_id=message_id, force_refresh=True)
            return

        if action == "rr":
            sk = parts[2] if len(parts) > 2 else ""
            sid = self._stmt_key_to_id.get(sk)
            if not sid:
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return
            self.bot.answer_callback(cb_id, "重新配對中…")
            self._render_or_send(chat_id, "⏳ 正在同步 Notion 帳本並重新配對中…", edit_message_id=message_id)
            try:
                runner = self._runner_factory()
                details = runner.rerun_reconcile(statement_id=sid, sync_ledger=True)
                self._details[sid] = details
                self._sync_recent_item_run(statement_id=sid, counts=details.get("counts"))
            except Exception as exc:
                logger.exception("Rerun reconcile failed")
                self._render_or_send(chat_id, f"❌ 重新配對失敗：{exc}", edit_message_id=message_id)
                return
            self.show_statement_overview(
                chat_id,
                statement_id=sid,
                edit_message_id=message_id,
                force_refresh=False,
                banner=str(details.get("message") or "🔁 重新配對完成"),
            )
            return

        if action == "ls":
            sk = parts[2] if len(parts) > 2 else ""
            idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            sid = self._stmt_key_to_id.get(sk)
            if not sid:
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return
            self.bot.answer_callback(cb_id)
            self.show_line_review(chat_id, statement_id=sid, idx=idx, edit_message_id=message_id)
            return

        if action == "ba":
            sk = parts[2] if len(parts) > 2 else ""
            page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            sid = self._stmt_key_to_id.get(sk)
            if not sid:
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return
            self.bot.answer_callback(cb_id)
            self.show_batch_review(chat_id, statement_id=sid, page=page, edit_message_id=message_id)
            return

        if action == "bt":
            sk = parts[2] if len(parts) > 2 else ""
            page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            lk = parts[4] if len(parts) > 4 else ""
            sid = self._stmt_key_to_id.get(sk)
            ref = self._line_key_to_ref.get(lk)
            if not sid or not ref or ref[0] != sid:
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return
            lid = ref[1]
            excluded = self._batch_excluded.setdefault(sid, set())
            if lid in excluded:
                excluded.remove(lid)
                self.bot.answer_callback(cb_id, "已恢復勾選")
            else:
                excluded.add(lid)
                self.bot.answer_callback(cb_id, "已取消此筆")
            self.show_batch_review(chat_id, statement_id=sid, page=page, edit_message_id=message_id)
            return

        if action == "bsel":
            sk = parts[2] if len(parts) > 2 else ""
            page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            mode = parts[4] if len(parts) > 4 else "all"
            sid = self._stmt_key_to_id.get(sk)
            if not sid:
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return
            details = self._load_details(sid, force_refresh=False)
            actionable = self._actionable_lines(details)
            if mode == "none":
                self._batch_excluded[sid] = {_line_page_id(ln) for ln in actionable}
                self.bot.answer_callback(cb_id, "已全部取消勾選")
            else:
                self._batch_excluded[sid] = set()
                self.bot.answer_callback(cb_id, "已全選")
            self.show_batch_review(chat_id, statement_id=sid, page=page, edit_message_id=message_id)
            return

        if action == "bgo":
            sk = parts[2] if len(parts) > 2 else ""
            sid = self._stmt_key_to_id.get(sk)
            if not sid:
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return
            self._execute_batch_book(
                cb_id=cb_id,
                chat_id=chat_id,
                user_id=user_id,
                statement_id=sid,
                edit_message_id=message_id,
            )
            return

        if action == "iglist":
            sk = parts[2] if len(parts) > 2 else ""
            sid = self._stmt_key_to_id.get(sk)
            if not sid:
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return
            self.bot.answer_callback(cb_id)
            self.show_ignored_lines(chat_id, statement_id=sid, edit_message_id=message_id)
            return

        if action in ("lk", "bk", "ig", "ed", "ro"):
            lk = parts[2] if len(parts) > 2 else ""
            ref = self._line_key_to_ref.get(lk)
            if not ref:
                self.bot.answer_callback(cb_id, "明細已過期，請重新輸入 /cc")
                return
            sid, line_page_id = ref
            details, ln, cur_idx = self._find_line_in_details(sid, line_page_id)
            if not ln:
                self.bot.answer_callback(cb_id, "找不到此明細")
                return

            if action == "ed":
                self._edit_state[str(user_id)] = {
                    "mode": "edit_line",
                    "statement_id": sid,
                    "line_page_id": line_page_id,
                    "line_key": lk,
                    "idx": cur_idx,
                    "created_at": time.time(),
                }
                self.bot.answer_callback(cb_id, "請直接回覆修改內容")
                self.bot.send_message(
                    chat_id,
                    (
                        f"✏️ 請回覆這筆帳單的實際品項或欄位：\n"
                        f"原始：{ln.get('date') or '—'} {ln.get('description') or ''}（{format_line_amount(ln)}）\n\n"
                        "• 直接打品項名稱（例：全聯買菜），AI 會自動推斷分類與專案\n"
                        "• 或手動指定（例：Costco烤雞 分類:家庭/食材 專案:日常 備註:聚餐）\n"
                        "• 輸入「取消」可結束編輯"
                    ),
                    reply_markup={"inline_keyboard": [[{"text": "❌ 取消編輯", "callback_data": "cc:xedit"}]]},
                )
                return

            runner = self._runner_factory()
            if action == "lk":
                sug_idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
                sugs = ln.get("suggested_ledgers") or []
                if sug_idx >= len(sugs):
                    self.bot.answer_callback(cb_id, "候選帳目已失效")
                    return
                sug = sugs[sug_idx]
                self.bot.answer_callback(cb_id, "綁定帳目中…")
                self._send_loading(
                    chat_id,
                    f"⏳ 正在綁定「{_truncate(sug.get('item') or '', 22)}」並更新 Notion 對帳狀態…",
                    edit_message_id=message_id,
                )
                res = runner.link_statement_line(
                    line_page_id=line_page_id,
                    ledger_page_ids=[str(x) for x in (sug.get("ledger_page_ids") or [])],
                    statement_id=sid,
                    statement_page_id=details.get("statement_page_id"),
                    candidate_id=ln.get("candidate_id"),
                )
                if res.get("status") != "ok":
                    logger.warning("CC link_statement_line failed sid=%s line=%s msg=%s", sid, line_page_id, res.get("message"))
                    self.bot.send_message(chat_id, f"❌ 綁定失敗：{res.get('message')}")
                    self.show_line_review(chat_id, statement_id=sid, idx=cur_idx, edit_message_id=message_id)
                    return
                self._update_cached_line_status(sid, line_page_id, "matched", res.get("counts"))
                self.bot.send_message(
                    chat_id,
                    f"{res.get('message')}｜{ln.get('date') or ''} {_truncate(ln.get('description') or '', 28)}",
                )
                self.show_line_review(chat_id, statement_id=sid, idx=cur_idx, edit_message_id=message_id)
                return

            if action == "bk":
                sugg_item = str(ln.get("suggested_item") or ln.get("description") or "")[:40]
                self.bot.answer_callback(cb_id, "轉記帳入帳中…")
                self._send_loading(
                    chat_id,
                    f"⏳ 正在將「{_truncate(sugg_item, 22)}」寫入 Notion 並匹配帳單，請稍候…",
                    edit_message_id=message_id,
                )
                res = runner.book_statement_line(
                    line_page_id=line_page_id,
                    item=sugg_item,
                    category=str(ln.get("suggested_category") or "家庭/雜項"),
                    payment_method=str(ln.get("payment_method") or details.get("default_target_card") or "N/A"),
                    necessity=str(ln.get("suggested_necessity") or "必要日常支出"),
                    project="日常",
                    tx_type=str(ln.get("suggested_tx_type") or "") or None,
                    statement_id=sid,
                    statement_page_id=details.get("statement_page_id"),
                    candidate_id=ln.get("candidate_id"),
                    user_id=user_id,
                )
                if res.get("status") != "ok":
                    logger.warning(
                        "CC book_statement_line(bk) failed sid=%s line=%s cat=%s tx=%s nec=%s msg=%s",
                        sid,
                        line_page_id,
                        ln.get("suggested_category"),
                        ln.get("suggested_tx_type"),
                        ln.get("suggested_necessity"),
                        res.get("message"),
                    )
                    self.bot.send_message(chat_id, f"❌ 轉記帳失敗：{res.get('message')}")
                    self.show_line_review(chat_id, statement_id=sid, idx=cur_idx, edit_message_id=message_id)
                    return
                self._update_cached_line_status(sid, line_page_id, "matched", res.get("counts"))
                self.bot.send_message(
                    chat_id,
                    str(res.get("message") or "✅ 已轉記帳並匹配"),
                    reply_markup={"inline_keyboard": [[{"text": "↩️ 撤銷這筆", "callback_data": "undo_last"}]]},
                )
                self.show_line_review(chat_id, statement_id=sid, idx=cur_idx, edit_message_id=message_id)
                return

            if action == "ig":
                self.bot.answer_callback(cb_id, "標記忽略…")
                self._send_loading(chat_id, "⏳ 正在標記為忽略…", edit_message_id=message_id)
                res = runner.ignore_statement_line(
                    line_page_id=line_page_id,
                    statement_id=sid,
                    candidate_id=ln.get("candidate_id"),
                )
                self._update_cached_line_status(sid, line_page_id, "ignored", res.get("counts"))
                self.bot.send_message(
                    chat_id,
                    f"🗑️ 已忽略：{ln.get('date') or ''} {_truncate(ln.get('description') or '', 28)}",
                )
                self.show_line_review(chat_id, statement_id=sid, idx=cur_idx, edit_message_id=message_id)
                return

            if action == "ro":
                self.bot.answer_callback(cb_id, "恢復明細…")
                self._send_loading(chat_id, "⏳ 正在恢復為未匹配…", edit_message_id=message_id)
                res = runner.reopen_statement_line(line_page_id=line_page_id, statement_id=sid)
                self._update_cached_line_status(sid, line_page_id, "unmatched", res.get("counts"))
                self.show_ignored_lines(chat_id, statement_id=sid, edit_message_id=message_id)
                return

        if action == "pcat":
            pdk = parts[2] if len(parts) > 2 else ""
            s_idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            pick = self._drafts.pop(pdk, None)
            if not pick or pick.get("kind") != "pick_cat":
                self.bot.answer_callback(cb_id, "選項已過期，請重新編輯")
                return
            sugs = pick.get("suggestions") or []
            if s_idx >= len(sugs):
                self.bot.answer_callback(cb_id, "無效分類選項")
                return
            chosen_cat = str(sugs[s_idx])
            self.bot.answer_callback(cb_id, f"已選 {chosen_cat}")
            rebuilt_parts: list[str] = []
            if pick.get("item_text"):
                rebuilt_parts.append(str(pick["item_text"]))
            rebuilt_parts.append(f"分類:{chosen_cat}")
            for k_label, k_field in [
                ("專案", "project"),
                ("付款", "payment_method"),
                ("必要性", "necessity"),
                ("類型", "tx_type"),
                ("備註", "detail"),
            ]:
                if pick.get(k_field):
                    rebuilt_parts.append(f"{k_label}:{pick[k_field]}")
            st_rebuilt = {
                "statement_id": pick["statement_id"],
                "line_page_id": pick["line_page_id"],
                "line_key": pick["line_key"],
                "idx": pick.get("idx", 0),
            }
            self._handle_edit_line_text(chat_id, user_id, st_rebuilt, " ".join(rebuilt_parts))
            return

        if action == "dc":
            dk = parts[2] if len(parts) > 2 else ""
            draft = self._drafts.pop(dk, None)
            if not draft or draft.get("kind") != "book_line":
                self.bot.answer_callback(cb_id, "預覽已過期，請重新操作")
                return
            self.bot.answer_callback(cb_id, "入帳中…")
            self._send_loading(
                chat_id,
                f"⏳ 正在將「{_truncate(str(draft['item']), 22)}」寫入 Notion 並匹配帳單，請稍候…",
                edit_message_id=message_id,
            )
            runner = self._runner_factory()
            sid = str(draft["statement_id"])
            res = runner.book_statement_line(
                line_page_id=str(draft["line_page_id"]),
                item=str(draft["item"]),
                category=str(draft["category"]),
                payment_method=str(draft["payment_method"]),
                necessity=str(draft["necessity"]),
                project=str(draft["project"]),
                tx_type=str(draft["tx_type"]),
                detail=str(draft["detail"]),
                statement_id=sid,
                statement_page_id=draft.get("statement_page_id"),
                candidate_id=draft.get("candidate_id"),
                user_id=user_id,
            )
            if res.get("status") != "ok":
                logger.warning(
                    "CC book_statement_line(dc) failed sid=%s line=%s draft=%s msg=%s",
                    sid,
                    draft.get("line_page_id"),
                    {k: draft.get(k) for k in ("item", "category", "tx_type", "necessity", "payment_method")},
                    res.get("message"),
                )
                self._render_or_send(chat_id, f"❌ 轉記帳失敗：{res.get('message')}", edit_message_id=message_id)
                return
            self._update_cached_line_status(sid, str(draft["line_page_id"]), "matched", res.get("counts"))
            self._render_or_send(
                chat_id,
                str(res.get("message") or "✅ 已轉記帳並匹配"),
                reply_markup={"inline_keyboard": [[{"text": "↩️ 撤銷這筆", "callback_data": "undo_last"}]]},
                edit_message_id=message_id,
            )
            self.show_line_review(chat_id, statement_id=sid, idx=int(draft.get("idx") or 0))
            return

        if action == "pay":
            sk = parts[2] if len(parts) > 2 else ""
            sid = self._stmt_key_to_id.get(sk)
            if not sid:
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return
            self.bot.answer_callback(cb_id)
            self.show_pay_bill_menu(chat_id, statement_id=sid, edit_message_id=message_id)
            return

        if action == "paygo":
            sk = parts[2] if len(parts) > 2 else ""
            p_idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            sid = self._stmt_key_to_id.get(sk)
            if not sid or p_idx >= len(DEFAULT_PAYER_ACCOUNTS):
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return
            payer = DEFAULT_PAYER_ACCOUNTS[p_idx]
            details = self._load_details(sid, force_refresh=False)
            amt = self._default_bill_amount(details)
            self.bot.answer_callback(cb_id, "寫入繳卡費中…")
            self._send_loading(
                chat_id,
                f"⏳ 正在寫入繳卡費（{payer} → {details.get('default_target_card') or details.get('bank') or ''} NT${round(amt):,}）…",
                edit_message_id=message_id,
            )
            runner = self._runner_factory()
            res = runner.book_statement_payment(
                statement_id=sid,
                amount=amt,
                payer_account=payer,
                target_card=details.get("default_target_card") or None,
                bank=details.get("bank") or None,
                period=details.get("period") or None,
                user_id=user_id,
            )
            if res.get("status") != "ok":
                self.bot.send_message(chat_id, f"❌ 記繳卡費失敗：{res.get('message')}")
                self.show_pay_bill_menu(chat_id, statement_id=sid, edit_message_id=message_id)
                return
            if sid in self._details:
                self._details[sid]["bill_payment"] = res.get("bill_payment")
            self.bot.send_message(
                chat_id,
                str(res.get("message") or "✅ 已記繳卡費"),
                reply_markup={"inline_keyboard": [[{"text": "↩️ 撤銷這筆", "callback_data": "undo_last"}]]},
            )
            self.show_statement_overview(chat_id, statement_id=sid, edit_message_id=message_id, force_refresh=False)
            return

        if action == "payc":
            sk = parts[2] if len(parts) > 2 else ""
            sid = self._stmt_key_to_id.get(sk)
            if not sid:
                self.bot.answer_callback(cb_id, "選單已過期，請重新輸入 /cc")
                return
            self._edit_state[str(user_id)] = {
                "mode": "custom_pay",
                "statement_id": sid,
                "created_at": time.time(),
            }
            self.bot.answer_callback(cb_id, "請輸入繳費金額／日期／帳戶")
            self.bot.send_message(
                chat_id,
                (
                    "✏️ 請回覆自訂繳卡費內容（日期與帳戶可省略）：\n"
                    "• 例：15800（今天、合庫）\n"
                    "• 例：15800 2026-12-20 台新 Richart\n"
                    "• 輸入「取消」可結束"
                ),
                reply_markup={"inline_keyboard": [[{"text": "❌ 取消", "callback_data": "cc:xedit"}]]},
            )
            return

        if action == "paydc":
            dk = parts[2] if len(parts) > 2 else ""
            draft = self._drafts.pop(dk, None)
            if not draft or draft.get("kind") != "pay_bill":
                self.bot.answer_callback(cb_id, "預覽已過期，請重新操作")
                return
            self.bot.answer_callback(cb_id, "寫入繳卡費中…")
            self._send_loading(
                chat_id,
                f"⏳ 正在寫入繳卡費（{draft['payer_account']} NT${round(float(draft['amount'])):,}）…",
                edit_message_id=message_id,
            )
            sid = str(draft["statement_id"])
            runner = self._runner_factory()
            res = runner.book_statement_payment(
                statement_id=sid,
                amount=float(draft["amount"]),
                payer_account=str(draft["payer_account"]),
                target_card=str(draft.get("target_card") or "") or None,
                date_str=str(draft.get("date") or "") or None,
                bank=str(draft.get("bank") or "") or None,
                period=str(draft.get("period") or "") or None,
                user_id=user_id,
            )
            if res.get("status") != "ok":
                self.bot.send_message(chat_id, f"❌ 記繳卡費失敗：{res.get('message')}")
                return
            if sid in self._details:
                self._details[sid]["bill_payment"] = res.get("bill_payment")
            self._render_or_send(
                chat_id,
                str(res.get("message") or "✅ 已記繳卡費"),
                reply_markup={"inline_keyboard": [[{"text": "↩️ 撤銷這筆", "callback_data": "undo_last"}]]},
                edit_message_id=message_id,
            )
            return

        self.bot.answer_callback(cb_id)
