# -*- coding: utf-8 -*-
"""Local interactive bookkeeping web dashboard (Flask + SQLite cache)."""

from __future__ import annotations

import argparse
import os
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, jsonify, render_template, request, send_file

from app.assistant_cli import _ASSISTANT_LAST_CREATED_KEY, _lock_snapshot
from app.quick_api_app import _bool_flag, _detect_image_mime, create_quick_api_blueprint
from app.services.automation_settings import (
    delete_recurring_rule,
    get_pdf_password_status,
    get_reporting_scopes_config,
    list_recurring_rules,
    save_reporting_scope_update,
    update_pdf_passwords,
    update_statement_source_enabled,
    upsert_recurring_rule,
)
from app.services.fast_bookkeeper import FastBookkeeper, _load_allowed_categories
from app.services.gmail_scanner import GmailExpenseScanner
from app.services.invoice_importer import InvoiceImporter, decode_csv_bytes
from app.services.kv_store import KVStore
from app.services.local_ledger import LocalLedger, get_default_scope, list_reporting_scopes
from app.services.lock_service import LockService
from app.services.project_options import get_project_options
from app.services.report_renderer import render_report_png
from app.services.statement_pdf_runner import DEFAULT_TELEGRAM_CHAT_ID, StatementPdfRunner
from app.shared.payment_resolver import _get_canonical_methods, normalize_payment_method
from app.shared.private_config import bot_handle, default_projects
from app.shared.project_resolver import resolve_best_project, sort_projects_for_display

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
COMMON_CURRENCIES = ["TWD", "JPY", "USD", "EUR", "KRW", "HKD", "GBP", "THB"]
MAX_BOOKKEEP_IMAGE_BYTES = 15 * 1024 * 1024
ALLOWED_NECESSITIES = [
    "必要日常支出",
    "想吃想買但合理",
    "療癒性支出",
    "衝動購物（提醒）",
    "N/A",
]


def create_dashboard_app(
    db_path: str | Path | None = None,
    *,
    rules_path: Path | None = None,
    password_path: Path | None = None,
    reporting_path: Path | None = None,
) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).resolve().parent / "templates"),
    )
    app.config["JSON_AS_ASCII"] = False
    app.register_blueprint(create_quick_api_blueprint())

    @app.context_processor
    def _private_template_values():
        return {"bot_handle": bot_handle(), "default_projects": default_projects()}

    def _ledger() -> LocalLedger:
        return LocalLedger(db_path)

    @app.get("/")
    def index():
        return render_template("dashboard.html")

    @app.get("/settings")
    def settings_page():
        return render_template("settings.html")

    @app.get("/statements")
    def statements_page():
        return render_template("statements.html")

    @app.get("/api/meta")
    def api_meta():
        ledger = _ledger()
        scope = (request.args.get("scope") or "").strip() or get_default_scope()
        opts = ledger.list_filter_options(scope=scope)
        now_ym = datetime.now(TAIPEI_TZ).strftime("%Y-%m")
        default_month = opts["months"][0] if opts["months"] else now_ym
        return jsonify(
            {
                "status": "ok",
                "default_scope": get_default_scope(),
                "active_scope": scope,
                "scopes": list_reporting_scopes(),
                "default_month": default_month,
                "last_sync_at": ledger.get_meta("last_sync_at"),
                "last_full_sync_at": ledger.get_meta("last_full_sync_at"),
                "db_path": str(ledger.db_path),
                "options": opts,
            }
        )

    @app.get("/api/summary")
    def api_summary():
        ledger = _ledger()
        scope = (request.args.get("scope") or "").strip() or get_default_scope()
        month = (request.args.get("month") or "").strip()
        start = (request.args.get("start") or "").strip()
        end = (request.args.get("end") or "").strip()
        trend_months = max(3, min(24, int(request.args.get("trend_months") or 12)))

        if start and end:
            summary = ledger.get_period_summary(start_date=start, end_date=end, label=f"{start} ~ {end}", scope=scope)
            end_month = end[:7]
        else:
            if not month:
                months = ledger.list_available_months(scope=scope)
                month = months[0] if months else datetime.now(TAIPEI_TZ).strftime("%Y-%m")
            summary = ledger.get_monthly_summary(month, scope=scope)
            end_month = month

        trend = ledger.get_monthly_trend(end_month=end_month, months=trend_months, scope=scope)
        return jsonify({"status": "ok", "summary": summary, "trend": trend})

    @app.get("/api/transactions")
    def api_transactions():
        ledger = _ledger()
        scope = (request.args.get("scope") or "").strip() or get_default_scope()
        res = ledger.query_transactions(
            year_month=(request.args.get("month") or "").strip() or None,
            start_date=(request.args.get("start") or "").strip() or None,
            end_date=(request.args.get("end") or "").strip() or None,
            category=(request.args.get("category") or "").strip() or None,
            payment=(request.args.get("payment") or "").strip() or None,
            project=(request.args.get("project") or "").strip() or None,
            necessity=(request.args.get("necessity") or "").strip() or None,
            tx_type=(request.args.get("tx_type") or "").strip() or None,
            advance_status=(request.args.get("advance_status") or "").strip() or None,
            q=(request.args.get("q") or "").strip() or None,
            scope=scope,
            limit=max(1, min(500, int(request.args.get("limit") or 200))),
            offset=max(0, int(request.args.get("offset") or 0)),
        )
        return jsonify({"status": "ok", "result": res})

    @app.get("/api/advances")
    def api_advances():
        ledger = _ledger()
        scope = (request.args.get("scope") or "").strip() or get_default_scope()
        return jsonify({"status": "ok", "result": ledger.get_advance_summary(scope=scope)})

    @app.post("/api/advances/settle")
    def api_advances_settle():
        ledger = _ledger()
        body = request.get_json(silent=True) or {}
        project = str(body.get("project") or "").strip()
        force = bool(body.get("force", False))
        record_surplus = bool(body.get("record_surplus_as_income", False))
        res = ledger.settle_project_advances(
            project,
            force=force,
            record_surplus_as_income=record_surplus,
            sync_before=not force,
        )
        code = 200 if res.get("status") in ("ok", "needs_confirm", "empty") else 500
        return jsonify(res), code

    @app.post("/api/sync")
    def api_sync():
        ledger = _ledger()
        body = request.get_json(silent=True) or {}
        full = bool(body.get("full", False))
        try:
            res = ledger.sync_from_notion(full=full)
            return jsonify({"status": "ok", "result": res})
        except Exception as e:
            return jsonify({"status": "error", "error": str(e)}), 500

    @app.get("/api/chart.png")
    def api_chart_png():
        ledger = _ledger()
        scope = (request.args.get("scope") or "").strip() or get_default_scope()
        month = (request.args.get("month") or "").strip()
        if not month:
            months = ledger.list_available_months(scope=scope)
            month = months[0] if months else datetime.now(TAIPEI_TZ).strftime("%Y-%m")
        summary = ledger.get_monthly_summary(month, scope=scope)
        trend = ledger.get_monthly_trend(end_month=month, months=6, scope=scope)
        tmp_dir = Path(tempfile.gettempdir()) / "bookkeeper_charts"
        out_path = render_report_png(summary, trend, tmp_dir / f"report-{scope}-{month}.png")
        return send_file(str(out_path), mimetype="image/png", download_name=f"report-{scope}-{month}.png")

    # ------------------------------------------------------------------
    # Tailnet-only Settings APIs (/settings)
    # ------------------------------------------------------------------

    @app.get("/api/settings/options")
    def api_settings_options():
        ledger = _ledger()
        opts = ledger.list_filter_options(scope="all")
        accounts = [m for m in _get_canonical_methods() if m != "N/A"]
        raw_projects = list(dict.fromkeys(default_projects() + list(opts.get("projects") or [])))
        recent_dated, undated = sort_projects_for_display(
            raw_projects,
            today=datetime.now(TAIPEI_TZ).date(),
            max_dated=10,
        )
        known_projects = ["日常"] + [p for p in (recent_dated + undated) if p != "日常"]
        return jsonify(
            {
                "status": "ok",
                "accounts": accounts,
                "categories": _load_allowed_categories(),
                "necessities": ALLOWED_NECESSITIES,
                "projects": known_projects,
            }
        )

    @app.get("/api/settings/rules")
    def api_settings_rules_list():
        return jsonify({"status": "ok", "rules": list_recurring_rules(rules_path)})

    @app.post("/api/settings/rules")
    def api_settings_rules_create():
        body = request.get_json(silent=True) or {}
        try:
            rule = upsert_recurring_rule(body, path=rules_path)
            return jsonify({"status": "ok", "rule": rule, "rules": list_recurring_rules(rules_path)})
        except ValueError as exc:
            return jsonify({"status": "error", "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"status": "error", "error": str(exc)}), 500

    @app.put("/api/settings/rules/<rule_id>")
    def api_settings_rules_update(rule_id: str):
        body = request.get_json(silent=True) or {}
        try:
            rule = upsert_recurring_rule(body, rule_id=rule_id, path=rules_path)
            return jsonify({"status": "ok", "rule": rule, "rules": list_recurring_rules(rules_path)})
        except ValueError as exc:
            return jsonify({"status": "error", "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"status": "error", "error": str(exc)}), 500

    @app.delete("/api/settings/rules/<rule_id>")
    def api_settings_rules_delete(rule_id: str):
        deleted = delete_recurring_rule(rule_id, path=rules_path)
        if not deleted:
            return jsonify({"status": "error", "error": "找不到規則"}), 404
        return jsonify({"status": "ok", "rules": list_recurring_rules(rules_path)})

    @app.post("/api/settings/rules/check-missing")
    def api_settings_rules_check_missing():
        scanner = GmailExpenseScanner(db_path=db_path)
        missing = scanner.check_missing_recurring_rules(
            dry_run=True,
            rules=list_recurring_rules(rules_path),
        )
        return jsonify({"status": "ok", "missing": missing})

    @app.get("/api/settings/pdf-passwords")
    def api_settings_pdf_passwords_get():
        return jsonify(
            {
                "status": "ok",
                "passwords": get_pdf_password_status(
                    password_path=password_path,
                    rules_path=rules_path,
                ),
            }
        )

    @app.post("/api/settings/pdf-passwords")
    def api_settings_pdf_passwords_post():
        body = request.get_json(silent=True) or {}
        try:
            status = update_pdf_passwords(
                default_password=body.get("default_password"),
                clear_default=bool(body.get("clear_default", False)),
                bank_overrides=body.get("bank_overrides"),
                password_path=password_path,
            )
            return jsonify({"status": "ok", "passwords": status})
        except Exception as exc:
            return jsonify({"status": "error", "error": str(exc)}), 500

    @app.post("/api/settings/pdf-passwords/test")
    def api_settings_pdf_passwords_test():
        body = request.get_json(silent=True) or {}
        source_id = str(body.get("source_id") or "").strip()
        days = max(1, min(180, int(body.get("days") or 90)))
        if not source_id:
            return jsonify({"status": "error", "message": "請指定 source_id"}), 400
        try:
            runner = StatementPdfRunner(
                db_path=db_path,
                password_path=password_path,
                rules_path=rules_path,
            )
            res = runner.test_decrypt_source(source_id, days=days)
            return jsonify(res), (200 if res.get("status") == "ok" else 400)
        except Exception as exc:
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.post("/api/settings/statement-sources/<source_id>")
    def api_settings_statement_source_toggle(source_id: str):
        body = request.get_json(silent=True) or {}
        updated = update_statement_source_enabled(
            source_id,
            bool(body.get("enabled", True)),
            path=rules_path,
        )
        if not updated:
            return jsonify({"status": "error", "error": "找不到帳單來源"}), 404
        return jsonify({"status": "ok", "source": updated})

    @app.get("/api/settings/scopes")
    def api_settings_scopes_get():
        ledger = _ledger()
        opts = ledger.list_filter_options(scope="all")
        cfg = get_reporting_scopes_config(reporting_path)
        accounts = sorted(set([m for m in _get_canonical_methods() if m != "N/A"] + list(opts.get("payments") or [])))
        projects = sorted(set(default_projects() + list(opts.get("projects") or [])))
        return jsonify(
            {
                "status": "ok",
                "config": cfg,
                "available_accounts": accounts,
                "available_projects": projects,
            }
        )

    @app.put("/api/settings/scopes/<scope_id>")
    def api_settings_scopes_put(scope_id: str):
        body = request.get_json(silent=True) or {}
        try:
            cfg = save_reporting_scope_update(
                scope_id,
                label=body.get("label"),
                exclude_accounts=body.get("exclude_accounts"),
                exclude_projects=body.get("exclude_projects"),
                include_accounts=body.get("include_accounts"),
                include_projects=body.get("include_projects"),
                path=reporting_path,
            )
            return jsonify({"status": "ok", "config": cfg})
        except ValueError as exc:
            return jsonify({"status": "error", "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"status": "error", "error": str(exc)}), 500

    # ------------------------------------------------------------------
    # Statements & Pending Candidates APIs (/statements)
    # ------------------------------------------------------------------

    @app.get("/api/statements/recent")
    def api_statements_recent():
        days = max(1, min(180, int(request.args.get("days") or 50)))
        source_id = (request.args.get("source_id") or "").strip() or None
        try:
            runner = StatementPdfRunner(
                db_path=db_path,
                password_path=password_path,
                rules_path=rules_path,
            )
            prev_checked_at = runner.ledger.get_meta("last_statement_list_at") or ""
            prev_days_raw = runner.ledger.get_meta("last_statement_list_days") or ""
            prev_latest_email = runner.ledger.get_meta("last_statement_latest_email_at") or ""
            stmts = runner.list_recent_statements(days=days, source_id=source_id)
            curr_checked_at = runner.ledger.get_meta("last_statement_list_at") or ""
            curr_latest_email = runner.ledger.get_meta("last_statement_latest_email_at") or ""
            return jsonify(
                {
                    "status": "ok",
                    "statements": stmts,
                    "runs": runner.list_runs(limit=30),
                    "scan_meta": {
                        "previous_checked_at": prev_checked_at,
                        "previous_days": int(prev_days_raw) if prev_days_raw.isdigit() else None,
                        "previous_latest_email_at": prev_latest_email,
                        "checked_at": curr_checked_at,
                        "days": days,
                        "latest_email_at": curr_latest_email,
                        "count": len(stmts),
                    },
                }
            )
        except Exception as exc:
            return jsonify({"status": "error", "error": str(exc)}), 500

    @app.post("/api/statements/reconcile")
    def api_statements_reconcile():
        body = request.get_json(silent=True) or {}
        source_id = str(body.get("source_id") or "").strip()
        message_id = str(body.get("message_id") or "").strip()
        notify_tg = bool(body.get("notify_telegram", True))
        dry_run = bool(body.get("dry_run", False))
        force = bool(body.get("force", False))
        if not source_id or not message_id:
            return jsonify({"status": "error", "message": "缺少 source_id 或 message_id"}), 400
        try:
            runner = StatementPdfRunner(
                db_path=db_path,
                password_path=password_path,
                rules_path=rules_path,
            )
            res = runner.process_statement(
                source_id=source_id,
                message_id=message_id,
                user_id=os.getenv("TELEGRAM_CHAT_ID", DEFAULT_TELEGRAM_CHAT_ID),
                notify_telegram=notify_tg,
                dry_run=dry_run,
                force=force,
            )
            code = 200 if res.get("status") in ("ok", "dry_run", "already_exists") else 400
            return jsonify(res), code
        except Exception as exc:
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.post("/api/statements/mark-completed")
    def api_statements_mark_completed():
        body = request.get_json(silent=True) or {}
        completed = bool(body.get("completed", True))
        source_id = str(body.get("source_id") or "").strip()
        message_id = str(body.get("message_id") or "").strip()
        bank = str(body.get("bank") or "").strip()
        period = str(body.get("period") or "").strip()
        filename = str(body.get("filename") or "").strip()
        statement_id = str(body.get("statement_id") or "").strip()
        kind = str(body.get("kind") or "credit_card").strip() or "credit_card"
        if not message_id and not statement_id:
            return jsonify({"status": "error", "message": "缺少 message_id 或 statement_id"}), 400
        try:
            runner = StatementPdfRunner(
                db_path=db_path,
                password_path=password_path,
                rules_path=rules_path,
            )
            if completed:
                res = runner.mark_statement_completed(
                    source_id=source_id,
                    message_id=message_id,
                    bank=bank,
                    period=period,
                    filename=filename,
                    statement_id=statement_id,
                    kind=kind,
                )
            else:
                res = runner.unmark_statement_completed(
                    message_id=message_id,
                    statement_id=statement_id,
                )
            return jsonify(res)
        except Exception as exc:
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.get("/api/statements/history")
    def api_statements_history():
        period = (request.args.get("period") or "").strip() or None
        bank = (request.args.get("bank") or "").strip() or None
        try:
            runner = StatementPdfRunner(
                db_path=db_path,
                password_path=password_path,
                rules_path=rules_path,
            )
            return jsonify(runner.list_credit_card_history(period=period, bank=bank))
        except Exception as exc:
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.post("/api/statements/<statement_id>/rerun")
    def api_statement_rerun(statement_id: str):
        body = request.get_json(silent=True) or {}
        bank = str(body.get("bank") or "").strip() or None
        period = str(body.get("period") or "").strip() or None
        sync_ledger = bool(body.get("sync_ledger", True))
        try:
            runner = StatementPdfRunner(
                db_path=db_path,
                password_path=password_path,
                rules_path=rules_path,
            )
            res = runner.rerun_reconcile(
                statement_id=statement_id,
                bank=bank,
                period=period,
                sync_ledger=sync_ledger,
            )
            return jsonify(res)
        except Exception as exc:
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.post("/api/statements/<statement_id>/pay-bill")
    def api_statement_pay_bill(statement_id: str):
        body = request.get_json(silent=True) or {}
        try:
            runner = StatementPdfRunner(
                db_path=db_path,
                password_path=password_path,
                rules_path=rules_path,
            )
            res = runner.book_statement_payment(
                statement_id=statement_id,
                amount=body.get("amount"),
                payer_account=str(body.get("payer_account") or "合庫").strip() or "合庫",
                target_card=str(body.get("target_card") or "").strip() or None,
                date_str=str(body.get("date") or "").strip() or None,
                bank=str(body.get("bank") or "").strip() or None,
                period=str(body.get("period") or "").strip() or None,
                user_id=os.getenv("TELEGRAM_CHAT_ID", DEFAULT_TELEGRAM_CHAT_ID),
            )
            code = 200 if res.get("status") == "ok" else 400
            return jsonify(res), code
        except Exception as exc:
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.get("/api/statements/<statement_id>/details")
    def api_statement_details(statement_id: str):
        fetch_billing = str(request.args.get("fetch_billing") or "").lower() in ("1", "true", "yes")
        source_id = (request.args.get("source_id") or "").strip() or None
        message_id = (request.args.get("message_id") or "").strip() or None
        try:
            runner = StatementPdfRunner(
                db_path=db_path,
                password_path=password_path,
                rules_path=rules_path,
            )
            res = runner.get_statement_details(
                statement_id=statement_id,
                fetch_billing_if_missing=fetch_billing,
                source_id=source_id,
                message_id=message_id,
            )
            return jsonify(res)
        except Exception as exc:
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.post("/api/statements/lines/<line_page_id>/ignore")
    def api_statement_line_ignore(line_page_id: str):
        body = request.get_json(silent=True) or {}
        statement_id = str(body.get("statement_id") or "").strip() or None
        candidate_id = body.get("candidate_id")
        try:
            runner = StatementPdfRunner(
                db_path=db_path,
                password_path=password_path,
                rules_path=rules_path,
            )
            res = runner.ignore_statement_line(
                line_page_id=line_page_id,
                statement_id=statement_id,
                candidate_id=int(candidate_id) if candidate_id else None,
            )
            return jsonify(res)
        except Exception as exc:
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.post("/api/statements/lines/<line_page_id>/reopen")
    def api_statement_line_reopen(line_page_id: str):
        body = request.get_json(silent=True) or {}
        statement_id = str(body.get("statement_id") or "").strip() or None
        try:
            runner = StatementPdfRunner(
                db_path=db_path,
                password_path=password_path,
                rules_path=rules_path,
            )
            res = runner.reopen_statement_line(
                line_page_id=line_page_id,
                statement_id=statement_id,
            )
            return jsonify(res)
        except Exception as exc:
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.post("/api/statements/lines/<line_page_id>/link")
    def api_statement_line_link(line_page_id: str):
        body = request.get_json(silent=True) or {}
        ledger_ids = body.get("ledger_page_ids") or []
        if isinstance(ledger_ids, str):
            ledger_ids = [ledger_ids]
        statement_id = str(body.get("statement_id") or "").strip() or None
        statement_page_id = str(body.get("statement_page_id") or "").strip() or None
        candidate_id = body.get("candidate_id")
        if not ledger_ids:
            return jsonify({"status": "error", "message": "請指定要綁定的帳目"}), 400
        try:
            runner = StatementPdfRunner(
                db_path=db_path,
                password_path=password_path,
                rules_path=rules_path,
            )
            res = runner.link_statement_line(
                line_page_id=line_page_id,
                ledger_page_ids=[str(x) for x in ledger_ids if str(x).strip()],
                statement_id=statement_id,
                statement_page_id=statement_page_id,
                candidate_id=int(candidate_id) if candidate_id else None,
            )
            code = 200 if res.get("status") == "ok" else 400
            return jsonify(res), code
        except Exception as exc:
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.post("/api/statements/lines/<line_page_id>/book")
    def api_statement_line_book(line_page_id: str):
        body = request.get_json(silent=True) or {}
        statement_id = str(body.get("statement_id") or "").strip() or None
        statement_page_id = str(body.get("statement_page_id") or "").strip() or None
        candidate_id = body.get("candidate_id")
        try:
            runner = StatementPdfRunner(
                db_path=db_path,
                password_path=password_path,
                rules_path=rules_path,
            )
            res = runner.book_statement_line(
                line_page_id=line_page_id,
                item=str(body.get("item") or "").strip(),
                category=str(body.get("category") or "").strip(),
                payment_method=str(body.get("payment_method") or "").strip(),
                necessity=str(body.get("necessity") or "必要日常支出").strip(),
                project=str(body.get("project") or "日常").strip(),
                tx_type=str(body.get("tx_type") or "").strip() or None,
                detail=str(body.get("detail") or "").strip() or None,
                statement_id=statement_id,
                statement_page_id=statement_page_id,
                candidate_id=int(candidate_id) if candidate_id else None,
                user_id=os.getenv("TELEGRAM_CHAT_ID", DEFAULT_TELEGRAM_CHAT_ID),
            )
            code = 200 if res.get("status") == "ok" else 400
            return jsonify(res), code
        except Exception as exc:
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.get("/api/gmail/status")
    def api_gmail_status():
        scanner = GmailExpenseScanner(db_path=db_path)
        limit = max(1, min(20, int(request.args.get("limit") or 5)))
        return jsonify({"status": "ok", **scanner.get_scan_status(recent_limit=limit)})

    @app.post("/api/gmail/scan")
    def api_gmail_scan():
        body = request.get_json(silent=True) or {}
        days = max(1, min(30, int(body.get("days") or 7)))
        max_messages = max(1, min(80, int(body.get("max_messages") or 40)))
        rescan_seen = bool(body.get("rescan_seen", False))
        try:
            scanner = GmailExpenseScanner(db_path=db_path)
            res = scanner.scan(
                days=days,
                max_messages=max_messages,
                rescan_seen=rescan_seen,
                trigger_source="web",
            )
            return jsonify(res)
        except Exception as exc:
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.get("/api/candidates")
    def api_candidates_list():
        scanner = GmailExpenseScanner(db_path=db_path)
        limit = max(1, min(100, int(request.args.get("limit") or 40)))
        return jsonify({"status": "ok", "candidates": scanner.list_pending_candidates(limit=limit)})

    @app.post("/api/candidates/<int:candidate_id>/suggest")
    def api_candidates_suggest(candidate_id: int):
        body = request.get_json(silent=True) or {}
        item_text = str(body.get("item") or "").strip()
        current_payment = str(body.get("payment_method") or "").strip() or None
        try:
            scanner = GmailExpenseScanner(db_path=db_path)
            opts = scanner.ledger.list_filter_options(scope="all")
            projects = list(dict.fromkeys(default_projects() + list(opts.get("projects") or [])))
            res = scanner.suggest_candidate_fields(
                candidate_id,
                item_text=item_text,
                current_payment=current_payment,
                projects=projects,
            )
            code = 200 if res.get("status") == "ok" else 400
            return jsonify(res), code
        except Exception as exc:
            return jsonify({"status": "error", "message": str(exc)}), 500

    @app.post("/api/candidates/<int:candidate_id>/book")
    def api_candidates_book(candidate_id: int):
        scanner = GmailExpenseScanner(db_path=db_path)
        body = request.get_json(silent=True) or {}
        payment_method = str(body.get("payment_method") or "").strip() or None
        book_mode = str(body.get("book_mode") or "").strip() or None
        item = str(body.get("item") or "").strip() or None
        category = str(body.get("category") or "").strip() or None
        necessity = str(body.get("necessity") or "").strip() or None
        tx_type = str(body.get("tx_type") or "").strip() or None
        project = str(body.get("project") or "").strip() or None
        detail = str(body.get("detail") or "").strip() or None
        res = scanner.book_candidate(
            candidate_id,
            user_id=os.getenv("TELEGRAM_CHAT_ID", DEFAULT_TELEGRAM_CHAT_ID),
            payment_method=payment_method,
            book_mode=book_mode,
            item=item,
            category=category,
            necessity=necessity,
            tx_type=tx_type,
            project=project,
            detail=detail,
        )
        code = 200 if res.get("status") in ("ok", "already_resolved") else 400
        return jsonify(res), code

    @app.post("/api/candidates/<int:candidate_id>/ignore")
    def api_candidates_ignore(candidate_id: int):
        scanner = GmailExpenseScanner(db_path=db_path)
        res = scanner.ignore_candidate(candidate_id)
        code = 200 if res.get("status") == "ok" else 404
        return jsonify(res), code

    # ------------------------------------------------------------------
    # Cloud Invoice CSV Pool APIs (/statements)
    # ------------------------------------------------------------------

    @app.get("/api/invoices")
    def api_invoices_list():
        importer = InvoiceImporter(db_path=db_path)
        limit = max(1, min(200, int(request.args.get("limit") or 60)))
        return jsonify(
            {
                "status": "ok",
                "invoices": importer.list_invoices(limit=limit),
                "import_status": importer.get_import_status(),
            }
        )

    @app.post("/api/invoices/import")
    def api_invoices_import():
        raw_text = ""
        dry_run = False
        if "file" in request.files:
            fh = request.files["file"]
            raw_text = decode_csv_bytes(fh.read())
            dry_run = str(request.form.get("dry_run") or "").lower() in ("1", "true", "yes")
        else:
            body = request.get_json(silent=True) or {}
            raw_text = str(body.get("csv_text") or "")
            dry_run = bool(body.get("dry_run", False))
        if not raw_text.strip():
            return jsonify({"status": "error", "message": "請上傳非空的雲端發票 CSV 檔案"}), 400
        try:
            importer = InvoiceImporter(db_path=db_path)
            res = importer.import_csv(raw_text, dry_run=dry_run)
            return jsonify(res)
        except Exception as exc:
            return jsonify({"status": "error", "message": str(exc)}), 400

    # ------------------------------------------------------------------
    # Tailnet-only Quick Bookkeeping Widget APIs
    # ------------------------------------------------------------------

    def _bookkeep_user_id() -> str:
        return (os.getenv("TELEGRAM_CHAT_ID") or DEFAULT_TELEGRAM_CHAT_ID).strip() or DEFAULT_TELEGRAM_CHAT_ID

    def _safe_locks(user_id: str) -> dict[str, str | None]:
        try:
            snap = _lock_snapshot(LockService(user_id))
            return {
                "project": snap.get("project"),
                "payment": snap.get("payment"),
                "currency": snap.get("currency"),
            }
        except Exception:
            return {"project": None, "payment": None, "currency": None}

    def _safe_has_undo(user_id: str) -> bool:
        try:
            cached = KVStore().get(_ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id))
            tx_ids = cached.get("transaction_ids") if isinstance(cached, dict) else []
            return bool(tx_ids)
        except Exception:
            return False

    def _format_bookkeep_payload(res, *, user_id: str, dry_run: bool = False) -> dict:
        payload = res.to_dict()
        ledger_changed = (not dry_run) and (
            res.status == "created"
            or (res.intent in ("undo", "update_last", "advance_settle") and res.status == "ok")
        )
        payload["locks"] = _safe_locks(user_id)
        payload["has_undo"] = _safe_has_undo(user_id)
        payload["ledger_changed"] = ledger_changed
        return payload

    @app.get("/api/bookkeep/status")
    def api_bookkeep_status():
        user_id = _bookkeep_user_id()
        force_refresh = _bool_flag(request.args.get("refresh"), False)
        projects: list[str] = []
        try:
            opts, _err = get_project_options(KVStore(), force_refresh=force_refresh)
            if opts:
                projects.extend(opts)
        except Exception:
            pass
        if not projects:
            try:
                ledger_opts = _ledger().list_filter_options(scope="all")
                projects.extend(ledger_opts.get("projects") or [])
            except Exception:
                pass
        deduped = sorted(set(p for p in projects if str(p).strip()))
        recent_dated, undated = sort_projects_for_display(
            deduped,
            today=datetime.now(TAIPEI_TZ).date(),
            max_dated=4,
        )
        payments = [m for m in _get_canonical_methods() if m != "N/A"]
        return jsonify(
            {
                "status": "ok",
                "locks": _safe_locks(user_id),
                "has_undo": _safe_has_undo(user_id),
                "projects": recent_dated + undated,
                "recent_dated": recent_dated,
                "payments": payments,
                "currencies": COMMON_CURRENCIES,
            }
        )

    @app.post("/api/bookkeep/text")
    def api_bookkeep_text():
        user_id = _bookkeep_user_id()
        body = request.get_json(silent=True) or {}
        text = str(body.get("text") or "").strip()
        dry_run = _bool_flag(body.get("dry_run"), False)
        if not text:
            return jsonify({"status": "clarify", "reply_text": "請輸入記帳內容。"}), 400

        lower = text.lower()
        if lower in ("/help", "help"):
            return jsonify(
                {
                    "status": "ok",
                    "intent": "help",
                    "reply_text": (
                        "📒 快速記帳指令與用法：\n"
                        "• 直接輸入口語記帳：例如「午餐 180 狗卡」「昨天全聯 450 現金」\n"
                        "• 直接貼上收據截圖（Cmd/Ctrl+V）或拖曳圖片上傳\n"
                        "• 修改上一筆：「上一筆改 200」「上一筆付款改現金」\n"
                        "• /status — 查看目前鎖定狀態\n"
                        "• /unlock — 解除所有鎖定\n"
                        "• /undo — 撤銷上一筆記帳"
                    ),
                    "locks": _safe_locks(user_id),
                    "has_undo": _safe_has_undo(user_id),
                    "ledger_changed": False,
                }
            )
        if lower == "/status":
            locks = _safe_locks(user_id)
            lines = ["📌 目前鎖定狀態："]
            for label, key in [("專案", "project"), ("付款方式", "payment"), ("幣別", "currency")]:
                if locks.get(key):
                    lines.append(f"• {label}：{locks[key]}")
            if len(lines) == 1:
                lines = ["ℹ️ 目前沒有任何鎖定（專案：日常）。"]
            return jsonify(
                {
                    "status": "ok",
                    "intent": "lock_status",
                    "reply_text": "\n".join(lines),
                    "locks": locks,
                    "has_undo": _safe_has_undo(user_id),
                    "ledger_changed": False,
                }
            )
        if lower == "/unlock":
            try:
                LockService(user_id).remove_all_locks()
            except Exception as exc:
                return jsonify({"status": "error", "reply_text": f"❌ 解除鎖定失敗：{exc}"}), 500
            return jsonify(
                {
                    "status": "ok",
                    "intent": "lock_clear",
                    "reply_text": "🔓 已解除所有鎖定。",
                    "locks": _safe_locks(user_id),
                    "has_undo": _safe_has_undo(user_id),
                    "ledger_changed": False,
                }
            )
        if lower == "/undo":
            try:
                res = FastBookkeeper()._exec_undo(
                    user_id=user_id,
                    transcript="",
                    used_model="direct",
                    dry_run=dry_run,
                )
            except Exception as exc:
                return jsonify({"status": "error", "reply_text": f"❌ 撤銷失敗：{exc}"}), 500
            return jsonify(_format_bookkeep_payload(res, user_id=user_id, dry_run=dry_run))

        try:
            res = FastBookkeeper().handle_text(text, user_id=user_id, dry_run=dry_run)
        except Exception as exc:
            return jsonify({"status": "error", "reply_text": f"❌ 處理失敗：{exc}"}), 500
        return jsonify(_format_bookkeep_payload(res, user_id=user_id, dry_run=dry_run))

    @app.post("/api/bookkeep/image")
    def api_bookkeep_image():
        user_id = _bookkeep_user_id()
        caption = str(request.form.get("caption") or "").strip()
        dry_run = _bool_flag(request.form.get("dry_run"), False)
        upload = request.files.get("image") or request.files.get("file")
        if upload is None:
            return jsonify({"status": "error", "reply_text": "未收到圖片檔案。"}), 400
        img_bytes = upload.read()
        if not img_bytes:
            return jsonify({"status": "error", "reply_text": "收到的圖片是空的。"}), 400
        if len(img_bytes) > MAX_BOOKKEEP_IMAGE_BYTES:
            return jsonify({"status": "error", "reply_text": "圖片檔案過大（上限 15MB）。"}), 400

        mime = _detect_image_mime(upload.filename, request.form.get("mime") or upload.mimetype)
        try:
            res = FastBookkeeper().handle_image(
                img_bytes,
                mime_type=mime,
                user_id=user_id,
                caption=caption,
                dry_run=dry_run,
            )
        except Exception as exc:
            return jsonify({"status": "error", "reply_text": f"❌ 圖片辨識失敗：{exc}"}), 500
        return jsonify(_format_bookkeep_payload(res, user_id=user_id, dry_run=dry_run))

    @app.post("/api/bookkeep/lock")
    def api_bookkeep_lock():
        user_id = _bookkeep_user_id()
        body = request.get_json(silent=True) or {}
        lock = LockService(user_id)

        clear = str(body.get("clear") or "").strip().lower()
        if clear == "all":
            lock.remove_all_locks()
            return jsonify(
                {
                    "status": "ok",
                    "intent": "lock_clear",
                    "reply_text": "🔓 已解除所有鎖定",
                    "locks": _safe_locks(user_id),
                    "has_undo": _safe_has_undo(user_id),
                    "ledger_changed": False,
                }
            )
        if clear == "project":
            lock.remove_project_lock()
        elif clear == "payment":
            lock.remove_payment_lock()
        elif clear == "currency":
            lock.remove_currency_lock()

        changes: list[str] = []
        cleared_labels: list[str] = []

        if "project" in body:
            raw_proj = str(body.get("project") or "").strip()
            if not raw_proj or raw_proj == "日常":
                lock.remove_project_lock()
                cleared_labels.append("專案")
            else:
                resolved, err = lock.resolve_project_name(raw_proj)
                if not resolved:
                    opts, _ = get_project_options(KVStore())
                    resolved = resolve_best_project(
                        raw_proj,
                        opts or [],
                        today=datetime.now(TAIPEI_TZ).date(),
                    )
                if not resolved:
                    return jsonify({"status": "error", "reply_text": err or f"找不到專案「{raw_proj}」"}), 400
                lock.set_project_lock(resolved)
                changes.append(f"專案 → {resolved}")

        if "payment" in body:
            raw_pay = str(body.get("payment") or "").strip()
            if not raw_pay:
                lock.remove_payment_lock()
                cleared_labels.append("付款方式")
            else:
                norm = normalize_payment_method(raw_pay)
                canonical = set(_get_canonical_methods())
                if canonical and norm not in canonical:
                    return jsonify({"status": "error", "reply_text": f"無效付款方式：{raw_pay}"}), 400
                lock.set_payment_lock(norm)
                changes.append(f"付款 → {norm}")

        if "currency" in body:
            raw_cur = str(body.get("currency") or "").strip().upper()
            if not raw_cur:
                lock.remove_currency_lock()
                cleared_labels.append("幣別")
            else:
                lock.set_currency_lock(raw_cur)
                changes.append(f"幣別 → {raw_cur}")

        if clear in ("project", "payment", "currency"):
            clear_map = {"project": "專案", "payment": "付款方式", "currency": "幣別"}
            if clear_map[clear] not in cleared_labels:
                cleared_labels.append(clear_map[clear])

        parts: list[str] = []
        if changes:
            parts.append("🔒 已鎖定：" + "；".join(changes))
        if cleared_labels:
            parts.append("🔓 已解除：" + "、".join(cleared_labels))
        reply = "\n".join(parts) if parts else "🔓 已更新鎖定狀態"
        return jsonify(
            {
                "status": "ok",
                "intent": "lock_set" if changes else "lock_clear",
                "reply_text": reply,
                "locks": _safe_locks(user_id),
                "has_undo": _safe_has_undo(user_id),
                "ledger_changed": False,
            }
        )

    @app.post("/api/bookkeep/undo")
    def api_bookkeep_undo():
        user_id = _bookkeep_user_id()
        try:
            res = FastBookkeeper()._exec_undo(
                user_id=user_id,
                transcript="",
                used_model="direct",
                dry_run=False,
            )
        except Exception as exc:
            return jsonify({"status": "error", "reply_text": f"❌ 撤銷失敗：{exc}"}), 500
        return jsonify(_format_bookkeep_payload(res, user_id=user_id, dry_run=False))

    return app


def main() -> int:
    ap = argparse.ArgumentParser(description="Run local Bookkeeper Dashboard web server")
    ap.add_argument("--host", default=os.getenv("DASHBOARD_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.getenv("DASHBOARD_PORT", "8765")))
    ap.add_argument("--db", default=None)
    args = ap.parse_args()

    app = create_dashboard_app(args.db)
    print(f"Bookkeeper Dashboard running at http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
