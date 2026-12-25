# -*- coding: utf-8 -*-
"""CLI for Gmail missing-expense scanner & nightly Telegram notification push."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import requests

from app.services.gmail_scanner import (
    GmailExpenseScanner,
    format_candidate_message,
    format_missing_recurring_alert,
)
from app.shared.private_config import CREDENTIALS_HOME, telegram_user_id

DEFAULT_CHAT_ID = telegram_user_id()
DEDICATED_TG_BOT_TOKEN_PATH = CREDENTIALS_HOME / "credentials" / "bookkeeper-tg-bot.token"


def _load_bot_token() -> str:
    tok = os.getenv("BOOKKEEPER_TG_BOT_TOKEN", "").strip()
    if tok:
        return tok
    if DEDICATED_TG_BOT_TOKEN_PATH.exists():
        tok = DEDICATED_TG_BOT_TOKEN_PATH.read_text(encoding="utf-8").strip()
        if tok:
            return tok
    raise RuntimeError("Dedicated Telegram bot token not found")


def _push_candidates_to_telegram(*, token: str, chat_id: str, candidates: list[dict], days: int) -> int:
    if not candidates:
        return 0
    base = f"https://api.telegram.org/bot{token}"
    header = f"🔍 晚間 Gmail 防漏帳提醒（近 {days} 天發現 {len(candidates)} 筆疑似尚未入帳）："
    requests.post(f"{base}/sendMessage", json={"chat_id": chat_id, "text": header}, timeout=15).raise_for_status()

    sent = 0
    for cand in candidates[:10]:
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
        r = requests.post(
            f"{base}/sendMessage",
            json={"chat_id": chat_id, "text": format_candidate_message(cand), "reply_markup": markup},
            timeout=15,
        )
        r.raise_for_status()
        sent += 1
    return sent


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Scan Gmail for unlogged expenses")
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--max-messages", type=int, default=35)
    ap.add_argument("--dry-run", action="store_true", help="Do not persist seen/candidates or notify Telegram")
    ap.add_argument("--rescan-seen", action="store_true", help="Re-evaluate already seen message IDs")
    ap.add_argument("--notify-telegram", action="store_true", help="Push newly found candidates to the Telegram bot")
    ap.add_argument("--skip-recurring-check", action="store_true", help="Skip monthly recurring transfer check")
    ap.add_argument("--chat-id", default=os.getenv("TELEGRAM_CHAT_ID", DEFAULT_CHAT_ID))
    ap.add_argument("--source", default="", help="Trigger source label (e.g. schedule, cli)")
    args = ap.parse_args(argv)

    trigger_source = (args.source or "").strip() or ("schedule" if args.notify_telegram else "cli")
    scanner = GmailExpenseScanner()
    res = scanner.scan(
        days=args.days,
        max_messages=args.max_messages,
        dry_run=args.dry_run,
        rescan_seen=args.rescan_seen,
        trigger_source=trigger_source,
    )

    missing_recurring: list[dict] = []
    if not args.skip_recurring_check:
        missing_recurring = scanner.check_missing_recurring_rules(dry_run=args.dry_run)
    res["missing_recurring"] = missing_recurring

    pushed = 0
    recurring_notified = False
    if args.notify_telegram and not args.dry_run:
        new_cands = res.get("new_candidates") or []
        token = _load_bot_token() if (new_cands or missing_recurring) else ""
        if new_cands:
            pushed = _push_candidates_to_telegram(
                token=token,
                chat_id=str(args.chat_id),
                candidates=new_cands,
                days=args.days,
            )
        if missing_recurring:
            alert_text = format_missing_recurring_alert(missing_recurring)
            if alert_text:
                requests.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": str(args.chat_id), "text": alert_text},
                    timeout=15,
                ).raise_for_status()
                recurring_notified = True

    res["pushed_to_telegram"] = pushed
    res["recurring_notified"] = recurring_notified
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
