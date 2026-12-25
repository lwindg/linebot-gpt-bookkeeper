# -*- coding: utf-8 -*-
"""Standalone lightweight Telegram Bookkeeping Bot (Gemini Flash multimodal).

Zero OpenClaw overhead: supports colloquial text, Telegram voice messages (.ogg),
receipt photos, 1-tap hiking project switching, undo, and instant PNG reports.

Token lookup order (MUST be a dedicated bot token, separate from OpenClaw):
  1. Env var BOOKKEEPER_TG_BOT_TOKEN
  2. File ~/.openclaw/credentials/bookkeeper-tg-bot.token
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

from app.assistant_cli import _lock_snapshot
from app.services.fast_bookkeeper import FastBookkeeper
from app.services.gmail_scanner import GmailExpenseScanner, format_candidate_message
from app.services.invoice_importer import InvoiceImporter, decode_csv_bytes
from app.services.kv_store import KVStore
from app.services.local_ledger import LocalLedger
from app.services.lock_service import LockService
from app.services.project_options import get_project_options
from app.services.report_renderer import format_telegram_summary, render_report_png
from app.services.telegram_cc_flow import CreditCardTelegramFlow, is_cc_trigger_text
from app.shared.private_config import CREDENTIALS_HOME, report_commands, telegram_user_id
from app.shared.project_resolver import sort_projects_for_display

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [tg_bk_bot] %(message)s",
)
logger = logging.getLogger("tg_bk_bot")

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
_REPO_ROOT = Path(__file__).resolve().parents[1]
BOT_TOKEN_PATH = CREDENTIALS_HOME / "credentials" / "bookkeeper-tg-bot.token"
DEFAULT_ALLOWED_USERS = {uid for uid in (telegram_user_id(),) if uid}


def load_bot_token() -> str:
    tok = os.getenv("BOOKKEEPER_TG_BOT_TOKEN", "").strip()
    if tok:
        return tok
    if BOT_TOKEN_PATH.exists():
        tok = BOT_TOKEN_PATH.read_text(encoding="utf-8").strip()
        if tok:
            return tok
    raise RuntimeError(
        f"Dedicated Telegram bot token not found. Set BOOKKEEPER_TG_BOT_TOKEN or write it to {BOT_TOKEN_PATH}"
    )


def load_allowed_users() -> set[str]:
    raw = os.getenv("BOOKKEEPER_TG_ALLOWED_USERS", "").strip()
    if not raw:
        return set(DEFAULT_ALLOWED_USERS)
    return {x.strip() for x in raw.split(",") if x.strip()}


class TelegramBookkeeperBot:
    def __init__(self, *, token: str, allowed_users: set[str]):
        self.token = token
        self.allowed_users = allowed_users
        self.api_base = f"https://api.telegram.org/bot{token}"
        self.file_base = f"https://api.telegram.org/file/bot{token}"
        self.bk = FastBookkeeper()
        self.running = True
        self.offset = 0
        self._cb_projects: dict[str, str] = {}
        self._cb_seq = 0
        self.cc_flow = CreditCardTelegramFlow(self)

    def _register_cb_project(self, project: str) -> str:
        for k, v in self._cb_projects.items():
            if v == project:
                return k
        self._cb_seq += 1
        key = str(self._cb_seq)
        self._cb_projects[key] = project
        return key

    def _call(self, method: str, payload: dict[str, Any] | None = None, *, timeout: int = 35) -> dict[str, Any]:
        resp = requests.post(f"{self.api_base}/{method}", json=payload or {}, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method} error: {data}")
        return data

    def send_chat_action(self, chat_id: int | str, action: str = "typing") -> None:
        try:
            self._call("sendChatAction", {"chat_id": chat_id, "action": action}, timeout=10)
        except Exception:
            pass

    def send_message(self, chat_id: int | str, text: str, *, reply_markup: dict | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self._call("sendMessage", payload, timeout=15)

    def edit_message_text(
        self,
        chat_id: int | str,
        message_id: int,
        text: str,
        *,
        reply_markup: dict | None = None,
    ) -> bool:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            resp = requests.post(f"{self.api_base}/editMessageText", json=payload, timeout=15)
            data = resp.json() if resp.content else {}
            if data.get("ok"):
                return True
            desc = str(data.get("description") or "").lower()
            if "message is not modified" in desc:
                return True
            logger.warning("editMessageText failed: %s", data)
            return False
        except Exception as exc:
            logger.warning("editMessageText error: %s", exc)
            return False

    def send_photo(self, chat_id: int | str, photo_path: Path, caption: str) -> None:
        safe_caption = caption if len(caption) <= 1000 else caption[:997] + "…"
        with photo_path.open("rb") as fh:
            resp = requests.post(
                f"{self.api_base}/sendPhoto",
                data={"chat_id": str(chat_id), "caption": safe_caption},
                files={"photo": (photo_path.name, fh, "image/png")},
                timeout=30,
            )
        resp.raise_for_status()

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            self._call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text}, timeout=10)
        except Exception:
            pass

    def download_file(self, file_id: str) -> tuple[bytes, str]:
        info = self._call("getFile", {"file_id": file_id}, timeout=15)
        file_path = (info.get("result") or {}).get("file_path") or ""
        if not file_path:
            raise RuntimeError("Telegram getFile returned empty file_path")
        resp = requests.get(f"{self.file_base}/{file_path}", timeout=30)
        resp.raise_for_status()
        return resp.content, file_path

    def _help_text(self, user_id: str) -> str:
        locks = _lock_snapshot(LockService(user_id))
        active = [f"{k}:{v}" for k, v in locks.items() if v and k != "reconcile"]
        lock_line = "、".join(active) if active else "無（預設日常）"
        extra_reports = "".join(f"  /{c['command']} — {c['description']}\n" for c in report_commands())
        return (
            "📒 輕量快速記帳小幫手（Gemini Flash 直連）\n\n"
            "• 直接打字或**按住麥克風語音**就能記帳、切專案、改上一筆\n"
            "• 直接傳**收據照片**也能自動辨識入帳\n"
            "• 快捷指令：\n"
            "  /cc [天數|歷史] — 選信用卡帳單對帳＆記帳\n"
            "  /projects — 一鍵切換登山／旅遊專案\n"
            "  /advances — 查看未結清代墊 ＆ 一鍵結清\n"
            "  /scan [天數] — 掃描 Gmail 檢查漏記帳目\n"
            "  /status — 查看目前鎖定狀態\n"
            "  /unlock — 解除所有鎖定\n"
            "  /undo — 撤銷上一筆記帳\n"
            "  /week — 近 7 日個人報表圖\n"
            "  /month [YYYY-MM] — 月度個人報表圖\n"
            f"{extra_reports}\n"
            f"📌 目前鎖定：{lock_line}"
        )

    def _send_projects_menu(self, chat_id: int | str, user_id: str) -> None:
        projects, _err = get_project_options(KVStore(), force_refresh=True)
        current = LockService(user_id).get_project_lock() or "日常"
        recent_dated, undated = sort_projects_for_display(
            projects or [],
            today=datetime.now(TAIPEI_TZ).date(),
            max_dated=4,
        )
        display_list = recent_dated + undated[:10]
        buttons: list[list[dict[str, str]]] = []
        row: list[dict[str, str]] = []
        for p in display_list:
            label = f"✅ {p}" if p == current else p
            # Telegram callback_data max 64 bytes
            cb = f"lp:{p}"
            if len(cb.encode("utf-8")) > 64:
                continue
            row.append({"text": label, "callback_data": cb})
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        buttons.append([{"text": "🔓 切回日常（解除專案鎖）", "callback_data": "unlock_project"}])
        buttons.append([{"text": "🔓 解除全部鎖定", "callback_data": "unlock_all"}])
        self.send_message(
            chat_id,
            f"🏔️ 選擇要鎖定的專案（目前：{current}）\n（上方為最近日期的 4 個行程專案）",
            reply_markup={"inline_keyboard": buttons},
        )

    def _send_instant_report(
        self,
        chat_id: int | str,
        *,
        mode: str,
        month: str | None = None,
        scope: str = "personal",
    ) -> None:
        self.send_chat_action(chat_id, "upload_photo")
        ledger = LocalLedger()
        try:
            ledger.sync_from_notion(full=False)
        except Exception as exc:
            logger.warning("Sync failed before report: %s", exc)

        now = datetime.now(TAIPEI_TZ)
        if mode == "weekly":
            end_dt = now.date()
            start_dt = end_dt - timedelta(days=6)
            prev_end = start_dt - timedelta(days=1)
            prev_start = prev_end - timedelta(days=6)
            summary = ledger.get_period_summary(
                start_date=start_dt.strftime("%Y-%m-%d"),
                end_date=end_dt.strftime("%Y-%m-%d"),
                label="近 7 日週報",
                compare_start=prev_start.strftime("%Y-%m-%d"),
                compare_end=prev_end.strftime("%Y-%m-%d"),
                elapsed_days=7,
                scope=scope,
            )
            end_month = end_dt.strftime("%Y-%m")
            out_name = f"bot-weekly-{scope}-{end_dt.strftime('%Y-%m-%d')}.png"
        else:
            ym = month or now.strftime("%Y-%m")
            summary = ledger.get_monthly_summary(ym, scope=scope)
            end_month = ym
            out_name = f"bot-monthly-{scope}-{ym}.png"

        trend = ledger.get_monthly_trend(end_month=end_month, months=6, scope=scope)
        out_path = render_report_png(summary, trend, _REPO_ROOT / "reports" / out_name)
        caption = format_telegram_summary(summary)
        self.send_photo(chat_id, out_path, caption)

    def _send_gmail_scan(self, chat_id: int | str, *, days: int = 3) -> None:
        self.send_chat_action(chat_id, "typing")
        try:
            scanner = GmailExpenseScanner()
            res = scanner.scan(days=days, trigger_source="telegram")
        except Exception as exc:
            logger.exception("Gmail scan failed")
            self.send_message(chat_id, f"❌ Gmail 掃描失敗：{exc}")
            return

        def _fmt_ts(iso: str) -> str:
            s = str(iso or "").strip()
            return s[:16].replace("T", " ") if len(s) >= 16 and s[10] == "T" else (s or "—")

        pending = res.get("pending_candidates") or []
        new_cnt = len(res.get("new_candidates") or [])
        prev = res.get("previous_run") or {}
        prev_line = ""
        if prev.get("finished_at") or prev.get("started_at"):
            prev_ran = _fmt_ts(prev.get("finished_at") or prev.get("started_at"))
            prev_cov = _fmt_ts(prev.get("latest_email_at") or prev.get("window_end") or prev.get("finished_at"))
            prev_line = f"• 前次掃描：{prev_ran}（涵蓋至 {prev_cov}）\n"
        latest_at = _fmt_ts(res.get("latest_email_at") or "")
        latest_subj = str(res.get("latest_email_subject") or "").strip()[:30]
        cov_line = (
            f"• 本次涵蓋至：{latest_at}" + (f"《{latest_subj}》" if latest_subj else "") + "\n"
            if latest_at != "—"
            else ""
        )
        summary = (
            f"🔍 Gmail 近 {days} 天掃描完成\n"
            f"{prev_line}"
            f"{cov_line}"
            f"• 檢查新信：{res.get('checked', 0)} 封（略過已讀 {res.get('skipped_seen', 0)}、已有紀錄 {res.get('matched_existing', 0)}、濾噪 {res.get('skipped_noise', 0)}）\n"
            f"• 新發現疑似漏記：{new_cnt} 筆（待確認合計 {len(pending)} 筆）"
        )
        self.send_message(chat_id, summary)

        for cand in pending[:10]:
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
            self.send_message(chat_id, format_candidate_message(cand), reply_markup=markup)

    def _send_advances_menu(self, chat_id: int | str) -> None:
        self.send_chat_action(chat_id, "typing")
        res = self.bk._exec_advance_status(transcript="", used_model="direct")
        receivables = (res.data or {}).get("receivables") or []
        buttons: list[list[dict[str, str]]] = []
        for r in receivables[:8]:
            proj = r["project"]
            key = self._register_cb_project(proj)
            bal = r["balance"]
            tag = "歸零可結清" if bal == 0 else (f"溢收{abs(bal)}" if bal < 0 else f"餘{bal}")
            buttons.append([{"text": f"✅ 結清「{proj}」（{tag}）", "callback_data": f"st:{key}"}])
        markup = {"inline_keyboard": buttons} if buttons else None
        self.send_message(chat_id, res.reply_text, reply_markup=markup)

    def _send_settle_response(self, chat_id: int | str, settle_res: dict[str, Any]) -> None:
        status = settle_res.get("status")
        msg = str(settle_res.get("message") or "")
        if status == "needs_confirm":
            proj = str(settle_res.get("project") or "")
            key = self._register_cb_project(proj)
            reason = settle_res.get("reason")
            if reason == "unpaid_balance":
                markup = {
                    "inline_keyboard": [
                        [{"text": "✅ 仍強制結清（全改已收款）", "callback_data": f"stf:{key}"}],
                        [{"text": "❌ 取消", "callback_data": "cancel"}],
                    ]
                }
                self.send_message(chat_id, msg, reply_markup=markup)
                return
            if reason == "surplus":
                surplus = settle_res.get("surplus", 0)
                markup = {
                    "inline_keyboard": [
                        [{"text": "✅ 直接結清（全改已收款）", "callback_data": f"stf:{key}"}],
                        [{"text": f"💰 結清＋零頭 NT${surplus:,} 記收入/其他", "callback_data": f"sti:{key}"}],
                        [{"text": "❌ 取消", "callback_data": "cancel"}],
                    ]
                }
                self.send_message(chat_id, msg, reply_markup=markup)
                return
        self.send_message(chat_id, msg)

    def _reply_fast_result(self, chat_id: int | str, res) -> None:
        if res.image_path and Path(res.image_path).exists():
            self.send_photo(chat_id, Path(res.image_path), res.reply_text)
            return
        if res.intent == "advance_settle" and isinstance(res.data, dict):
            self._send_settle_response(chat_id, res.data)
            return
        if res.intent == "advance_status" and isinstance(res.data, dict):
            receivables = res.data.get("receivables") or []
            buttons: list[list[dict[str, str]]] = []
            for r in receivables[:8]:
                proj = r["project"]
                key = self._register_cb_project(proj)
                bal = r["balance"]
                tag = "歸零可結清" if bal == 0 else (f"溢收{abs(bal)}" if bal < 0 else f"餘{bal}")
                buttons.append([{"text": f"✅ 結清「{proj}」（{tag}）", "callback_data": f"st:{key}"}])
            markup = {"inline_keyboard": buttons} if buttons else None
            self.send_message(chat_id, res.reply_text, reply_markup=markup)
            return
        markup = None
        if res.status == "created":
            markup = {"inline_keyboard": [[{"text": "↩️ 撤銷這筆", "callback_data": "undo_last"}]]}
        self.send_message(chat_id, res.reply_text, reply_markup=markup)

    def handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = cb.get("id", "")
        user_id = str((cb.get("from") or {}).get("id") or "")
        if user_id not in self.allowed_users:
            self.answer_callback(cb_id, "未授權")
            return
        msg = cb.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        data = str(cb.get("data") or "")

        if data.startswith("cc:"):
            if chat_id:
                self.cc_flow.handle_callback(
                    cb_id=cb_id,
                    chat_id=chat_id,
                    user_id=user_id,
                    message_id=msg.get("message_id"),
                    data=data,
                )
            else:
                self.answer_callback(cb_id)
            return

        if data == "undo_last":
            res = self.bk._exec_undo(user_id=user_id, transcript="", used_model="direct", dry_run=False)
            self.answer_callback(cb_id, "已撤銷" if res.status == "ok" else "無法撤銷")
            if chat_id:
                self.send_message(chat_id, res.reply_text)
        elif data == "unlock_all":
            LockService(user_id).remove_all_locks()
            self.answer_callback(cb_id, "已全部解鎖")
            if chat_id:
                self.send_message(chat_id, "🔓 已解除所有鎖定（專案／付款／幣別）。")
        elif data == "unlock_project":
            LockService(user_id).remove_project_lock()
            self.answer_callback(cb_id, "已切回日常")
            if chat_id:
                self.send_message(chat_id, "🔓 已解除專案鎖定，恢復預設「日常」。")
        elif data.startswith("lp:"):
            proj = data[3:]
            LockService(user_id).set_project_lock(proj)
            self.answer_callback(cb_id, f"已鎖定 {proj}")
            if chat_id:
                self.send_message(chat_id, f"🔒 專案已鎖定為：{proj}\n後續記帳會自動帶入此專案。")
        elif data.startswith("st:") or data.startswith("stf:") or data.startswith("sti:"):
            kind, key = data.split(":", 1)
            proj = self._cb_projects.get(key)
            if not proj:
                self.answer_callback(cb_id, "按鈕已過期，請重新 /advances")
                return
            self.answer_callback(cb_id, "處理中…")
            force = kind in ("stf", "sti")
            rec_inc = kind == "sti"
            res = LocalLedger().settle_project_advances(
                proj,
                force=force,
                record_surplus_as_income=rec_inc,
                sync_before=not force,
            )
            if chat_id:
                self._send_settle_response(chat_id, res)
        elif data.startswith("gmb:") or data.startswith("gmi:"):
            kind, raw_id = data.split(":", 1)
            try:
                cid = int(raw_id)
            except ValueError:
                self.answer_callback(cb_id, "無效項目")
                return
            scanner = GmailExpenseScanner()
            if kind == "gmb":
                self.answer_callback(cb_id, "入帳中…")
                res = scanner.book_candidate(cid, user_id=user_id)
                if chat_id:
                    markup = {"inline_keyboard": [[{"text": "↩️ 撤銷這筆", "callback_data": "undo_last"}]]} if res.get("status") == "ok" else None
                    self.send_message(chat_id, str(res.get("message") or ""), reply_markup=markup)
            else:
                res = scanner.ignore_candidate(cid)
                self.answer_callback(cb_id, "已忽略")
                if chat_id:
                    self.send_message(chat_id, str(res.get("message") or ""))
        elif data == "cancel":
            self.answer_callback(cb_id, "已取消")
            if chat_id:
                self.send_message(chat_id, "已取消結清。")
        else:
            self.answer_callback(cb_id)

    def handle_message(self, msg: dict[str, Any]) -> None:
        user_id = str((msg.get("from") or {}).get("id") or "")
        chat_id = (msg.get("chat") or {}).get("id")
        if not chat_id or user_id not in self.allowed_users:
            logger.warning("Ignored message from unauthorized user_id=%s", user_id)
            return

        # 1) Voice / Audio message
        voice = msg.get("voice") or msg.get("audio")
        if voice and voice.get("file_id"):
            self.send_chat_action(chat_id, "typing")
            try:
                audio_bytes, fpath = self.download_file(str(voice["file_id"]))
                mime = str(voice.get("mime_type") or "audio/ogg")
                if fpath.endswith(".m4a"):
                    mime = "audio/mp4"
                res = self.bk.handle_audio(
                    audio_bytes,
                    mime_type=mime,
                    user_id=user_id,
                    caption=str(msg.get("caption") or ""),
                )
                self._reply_fast_result(chat_id, res)
            except Exception as exc:
                logger.exception("Voice handling failed")
                self.send_message(chat_id, f"❌ 語音處理失敗：{exc}")
            return

        # 2) Receipt photo
        photos = msg.get("photo")
        if isinstance(photos, list) and photos:
            self.send_chat_action(chat_id, "typing")
            try:
                best = photos[-1]
                img_bytes, _fpath = self.download_file(str(best["file_id"]))
                res = self.bk.handle_image(
                    img_bytes,
                    mime_type="image/jpeg",
                    user_id=user_id,
                    caption=str(msg.get("caption") or ""),
                )
                self._reply_fast_result(chat_id, res)
            except Exception as exc:
                logger.exception("Photo handling failed")
                self.send_message(chat_id, f"❌ 圖片辨識失敗：{exc}")
            return

        # 2.5) Cloud Invoice CSV document
        doc = msg.get("document")
        if isinstance(doc, dict) and doc.get("file_id"):
            fname = str(doc.get("file_name") or "").strip()
            mime = str(doc.get("mime_type") or "").lower()
            if fname.lower().endswith(".csv") or "csv" in mime:
                self.send_chat_action(chat_id, "typing")
                try:
                    raw_bytes, _fpath = self.download_file(str(doc["file_id"]))
                    raw_text = decode_csv_bytes(raw_bytes)
                    res = InvoiceImporter().import_csv(raw_text, dry_run=False)
                    skipped_s = f"｜⏭️ 已匯過略過 {res['skipped_existing_count']} 張" if res.get("skipped_existing_count") else ""
                    lines = [
                        f"🧾 雲端發票匯入完成（{fname or 'CSV'}）",
                        f"• 共 {res['total_invoices']} 張{skipped_s}｜✅ 已入帳 {res['matched_count']} 張｜🛵 已含於外送單 {res['included_platform_count']} 張",
                        f"• 🔔 疑似漏記：{res['unlogged_count']} 張（新增 {res['candidates_created']} 筆待確認）",
                    ]
                    for pa in res.get("platform_alerts") or []:
                        lines.append(f"⚠️ {pa['date']} {pa['seller']} NT${round(pa['total']):,}：{pa.get('match_note')}")
                    self.send_message(chat_id, "\n".join(lines))
                    for cand in (res.get("created_candidates") or [])[:10]:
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
                        self.send_message(chat_id, format_candidate_message(cand), reply_markup=markup)
                except Exception as exc:
                    logger.exception("CSV invoice import failed")
                    self.send_message(chat_id, f"❌ 發票 CSV 匯入失敗：{exc}")
                return

        # 3) Text / commands
        text = str(msg.get("text") or "").strip()
        if not text:
            return

        lower = text.lower()
        if lower.startswith("/"):
            if lower == "/cancel":
                if self.cc_flow.has_active_edit(user_id):
                    self.cc_flow.clear_edit_state(user_id)
                    self.send_message(chat_id, "已取消編輯。")
                    return
            else:
                self.cc_flow.clear_edit_state(user_id)

        if lower in ("/start", "/help"):
            self.send_message(chat_id, self._help_text(user_id))
            return
        if lower == "/cc" or lower.startswith("/cc "):
            self.cc_flow.handle_command(chat_id, user_id, text)
            return
        if lower == "/projects":
            self._send_projects_menu(chat_id, user_id)
            return
        if lower == "/advances":
            self._send_advances_menu(chat_id)
            return
        if lower.startswith("/scan"):
            parts = text.split()
            days = 3
            if len(parts) > 1:
                try:
                    days = max(1, min(30, int(parts[1])))
                except ValueError:
                    days = 3
            self._send_gmail_scan(chat_id, days=days)
            return
        if lower == "/status":
            snap = _lock_snapshot(LockService(user_id))
            lines = ["📌 目前鎖定狀態："]
            for label, key in [("專案", "project"), ("付款方式", "payment"), ("幣別", "currency")]:
                if snap.get(key):
                    lines.append(f"• {label}：{snap[key]}")
            if len(lines) == 1:
                lines = ["ℹ️ 目前沒有任何鎖定（專案：日常）。"]
            self.send_message(
                chat_id,
                "\n".join(lines),
                reply_markup={"inline_keyboard": [[{"text": "🔓 解除全部鎖定", "callback_data": "unlock_all"}]]},
            )
            return
        if lower == "/unlock":
            LockService(user_id).remove_all_locks()
            self.send_message(chat_id, "🔓 已解除所有鎖定。")
            return
        if lower == "/undo":
            res = self.bk._exec_undo(user_id=user_id, transcript="", used_model="direct", dry_run=False)
            self.send_message(chat_id, res.reply_text)
            return
        if lower == "/week":
            self._send_instant_report(chat_id, mode="weekly", scope="personal")
            return
        if lower.startswith("/month"):
            parts = text.split()
            ym = parts[1].strip() if len(parts) > 1 else None
            self._send_instant_report(chat_id, mode="monthly", month=ym, scope="personal")
            return
        for cmd in report_commands():
            if lower.startswith(f"/{cmd['command']}"):
                parts = text.split()
                ym = parts[1].strip() if len(parts) > 1 else None
                self._send_instant_report(chat_id, mode="monthly", month=ym, scope=cmd["scope"])
                return

        if self.cc_flow.handle_text_input(chat_id, user_id, text):
            return
        if is_cc_trigger_text(text):
            self.cc_flow.send_recent_menu(chat_id)
            return

        # Natural language text -> Gemini Flash fast bookkeeper
        self.send_chat_action(chat_id, "typing")
        try:
            res = self.bk.handle_text(text, user_id=user_id)
            self._reply_fast_result(chat_id, res)
        except Exception as exc:
            logger.exception("Text handling failed")
            self.send_message(chat_id, f"❌ 處理失敗：{exc}")

    def _register_bot_commands(self) -> None:
        commands = [
            {"command": "cc", "description": "選信用卡帳單對帳＆記帳"},
            {"command": "scan", "description": "掃描 Gmail 檢查漏記帳目"},
            {"command": "advances", "description": "查看未結清代墊＆一鍵結清"},
            {"command": "projects", "description": "一鍵切換登山／旅遊專案"},
            {"command": "week", "description": "近 7 日個人報表圖"},
            {"command": "month", "description": "月度個人報表圖"},
            *({"command": c["command"], "description": c["description"]} for c in report_commands()),
            {"command": "status", "description": "查看目前鎖定狀態"},
            {"command": "unlock", "description": "解除所有鎖定"},
            {"command": "undo", "description": "撤銷上一筆記帳"},
            {"command": "help", "description": "查看指令說明"},
        ]
        try:
            self._call("setMyCommands", {"commands": commands}, timeout=10)
        except Exception as exc:
            logger.warning("setMyCommands failed (non-fatal): %s", exc)

    def run_forever(self) -> None:
        logger.info("Starting TelegramBookkeeperBot (model=%s, allowed=%s)", self.bk.model, sorted(self.allowed_users))
        self._register_bot_commands()
        while self.running:
            try:
                data = self._call(
                    "getUpdates",
                    {
                        "offset": self.offset,
                        "timeout": 30,
                        "allowed_updates": ["message", "callback_query"],
                    },
                    timeout=40,
                )
                for upd in data.get("result") or []:
                    upd_id = int(upd.get("update_id") or 0)
                    if upd_id >= self.offset:
                        self.offset = upd_id + 1
                    try:
                        if upd.get("callback_query"):
                            self.handle_callback(upd["callback_query"])
                        elif upd.get("message"):
                            self.handle_message(upd["message"])
                    except Exception:
                        logger.exception("Error processing update_id=%s", upd_id)
            except requests.Timeout:
                continue
            except Exception as exc:
                logger.warning("Polling error: %s; retrying in 3s", exc)
                time.sleep(3)


def main() -> int:
    token = load_bot_token()
    allowed = load_allowed_users()
    bot = TelegramBookkeeperBot(token=token, allowed_users=allowed)

    def _stop(_sig, _frame):
        logger.info("Shutdown signal received")
        bot.running = False

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    bot.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
