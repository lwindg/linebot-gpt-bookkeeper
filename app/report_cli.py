# -*- coding: utf-8 -*-
"""CLI for Notion -> SQLite sync, exact financial queries, and PNG chart generation."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.services.local_ledger import LocalLedger
from app.services.report_renderer import format_telegram_summary, render_report_png

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
_REPO_ROOT = Path(__file__).resolve().parents[1]


def _print_json(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    sys.stdout.write("\n")


def _resolve_period_summary(ledger: LocalLedger, args: argparse.Namespace) -> tuple[dict, str]:
    now = datetime.now(TAIPEI_TZ)
    scope = getattr(args, "scope", None)
    if getattr(args, "start", None) and getattr(args, "end", None):
        summary = ledger.get_period_summary(
            start_date=args.start,
            end_date=args.end,
            label=f"{args.start} ~ {args.end}",
            scope=scope,
        )
        end_month = args.end[:7]
        return summary, end_month

    if getattr(args, "days", None):
        days = max(1, int(args.days))
        end_dt = now.date()
        start_dt = end_dt - timedelta(days=days - 1)
        prev_end = start_dt - timedelta(days=1)
        prev_start = prev_end - timedelta(days=days - 1)
        summary = ledger.get_period_summary(
            start_date=start_dt.strftime("%Y-%m-%d"),
            end_date=end_dt.strftime("%Y-%m-%d"),
            label=f"近 {days} 日",
            compare_start=prev_start.strftime("%Y-%m-%d"),
            compare_end=prev_end.strftime("%Y-%m-%d"),
            elapsed_days=days,
            scope=scope,
        )
        return summary, end_dt.strftime("%Y-%m")

    month = getattr(args, "month", None) or now.strftime("%Y-%m")
    summary = ledger.get_monthly_summary(month, scope=scope)
    return summary, month


def cmd_sync(args: argparse.Namespace) -> int:
    ledger = LocalLedger(args.db)
    res = ledger.sync_from_notion(full=bool(args.full))
    _print_json({"status": "ok", "result": res})
    return 0


def cmd_summary(args: argparse.Namespace) -> int:
    ledger = LocalLedger(args.db)
    sync_info = None
    if args.sync or not ledger.get_meta("last_sync_at"):
        sync_info = ledger.sync_from_notion(full=bool(args.full_sync))

    summary, end_month = _resolve_period_summary(ledger, args)
    trend = ledger.get_monthly_trend(end_month=end_month, months=int(args.trend_months), scope=getattr(args, "scope", None))
    text = format_telegram_summary(summary)

    if args.json:
        _print_json({"status": "ok", "sync": sync_info, "summary": summary, "trend": trend, "text": text})
    else:
        sys.stdout.write(text + "\n")
    return 0


def cmd_chart(args: argparse.Namespace) -> int:
    ledger = LocalLedger(args.db)
    sync_info = None
    if args.sync or not ledger.get_meta("last_sync_at"):
        sync_info = ledger.sync_from_notion(full=bool(args.full_sync))

    summary, end_month = _resolve_period_summary(ledger, args)
    trend = ledger.get_monthly_trend(end_month=end_month, months=int(args.trend_months), scope=getattr(args, "scope", None))

    if args.out:
        out_path = Path(args.out)
    else:
        slug = (summary.get("year_month") or f"{summary.get('start_date')}_{summary.get('end_date')}").replace("/", "-")
        scope_prefix = f"{summary.get('scope')}-" if summary.get("scope") and summary.get("scope") != "personal" else ""
        out_path = _REPO_ROOT / "reports" / f"report-{scope_prefix}{slug}.png"

    rendered = render_report_png(summary, trend, out_path)
    text = format_telegram_summary(summary)
    _print_json(
        {
            "status": "ok",
            "image_path": str(rendered.resolve()),
            "sync": sync_info,
            "summary": {
                "label": summary.get("label"),
                "total_expense": summary.get("total_expense"),
                "total_income": summary.get("total_income"),
                "daily_avg": summary.get("daily_avg"),
                "expense_count": summary.get("expense_count"),
                "mom_pct": summary.get("mom_pct"),
            },
            "caption": text,
        }
    )
    return 0


def cmd_query(args: argparse.Namespace) -> int:
    ledger = LocalLedger(args.db)
    if args.sync or not ledger.get_meta("last_sync_at"):
        ledger.sync_from_notion(full=False)

    res = ledger.query_transactions(
        year_month=args.month,
        start_date=args.start,
        end_date=args.end,
        category=args.category,
        payment=args.payment,
        project=args.project,
        necessity=args.necessity,
        tx_type=args.tx_type,
        q=args.q,
        scope=getattr(args, "scope", None),
        limit=int(args.limit),
    )
    _print_json({"status": "ok", "result": res})
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="report_cli", description="Bookkeeper SQLite sync, query, and PNG chart reporter")
    ap.add_argument("--db", default=None, help="Optional custom SQLite db path")
    sub = ap.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync", help="Sync transactions from Notion to local SQLite")
    p_sync.add_argument("--full", action="store_true", help="Force full resync and reconcile deleted rows")
    p_sync.set_defaults(func=cmd_sync)

    p_sum = sub.add_parser("summary", help="Show financial summary for a month or date range")
    p_sum.add_argument("--month", default=None, help="Target month YYYY-MM (defaults to current month)")
    p_sum.add_argument("--days", type=int, default=None, help="Rolling last N days (e.g. 7 for weekly)")
    p_sum.add_argument("--start", default=None, help="Custom start date YYYY-MM-DD")
    p_sum.add_argument("--end", default=None, help="Custom end date YYYY-MM-DD")
    p_sum.add_argument("--trend-months", type=int, default=6)
    p_sum.add_argument("--scope", default=None, help="Reporting scope id from reporting.yaml (e.g. personal / all)")
    p_sum.add_argument("--sync", action="store_true", help="Incremental sync from Notion before reporting")
    p_sum.add_argument("--full-sync", action="store_true", help="Full sync from Notion before reporting")
    p_sum.add_argument("--json", action="store_true", help="Emit full JSON output")
    p_sum.set_defaults(func=cmd_summary)

    p_chart = sub.add_parser("chart", help="Render PNG infographic chart for Telegram/OpenClaw")
    p_chart.add_argument("--month", default=None, help="Target month YYYY-MM (defaults to current month)")
    p_chart.add_argument("--days", type=int, default=None, help="Rolling last N days (e.g. 7 for weekly)")
    p_chart.add_argument("--start", default=None, help="Custom start date YYYY-MM-DD")
    p_chart.add_argument("--end", default=None, help="Custom end date YYYY-MM-DD")
    p_chart.add_argument("--trend-months", type=int, default=6)
    p_chart.add_argument("--scope", default=None, help="Reporting scope id from reporting.yaml (e.g. personal / all)")
    p_chart.add_argument("--out", default=None, help="Output PNG file path")
    p_chart.add_argument("--sync", action="store_true", help="Incremental sync from Notion before rendering")
    p_chart.add_argument("--full-sync", action="store_true", help="Full sync from Notion before rendering")
    p_chart.set_defaults(func=cmd_chart)

    p_q = sub.add_parser("query", help="Search/filter local ledger transactions")
    p_q.add_argument("--month", default=None)
    p_q.add_argument("--start", default=None)
    p_q.add_argument("--end", default=None)
    p_q.add_argument("--category", default=None)
    p_q.add_argument("--payment", default=None)
    p_q.add_argument("--project", default=None)
    p_q.add_argument("--necessity", default=None)
    p_q.add_argument("--tx-type", default=None)
    p_q.add_argument("--q", default=None, help="Keyword search in item/detail/note/category")
    p_q.add_argument("--scope", default=None, help="Reporting scope id from reporting.yaml (e.g. personal / all)")
    p_q.add_argument("--limit", type=int, default=30)
    p_q.add_argument("--sync", action="store_true")
    p_q.set_defaults(func=cmd_query)

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
