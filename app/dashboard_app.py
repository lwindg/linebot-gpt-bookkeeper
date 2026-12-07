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

from app.quick_api_app import create_quick_api_blueprint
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
from app.services.fast_bookkeeper import _load_allowed_categories
from app.services.gmail_scanner import GmailExpenseScanner
from app.services.invoice_importer import InvoiceImporter, decode_csv_bytes
from app.services.local_ledger import LocalLedger, get_default_scope, list_reporting_scopes
from app.services.report_renderer import render_report_png
from app.services.statement_pdf_runner import DEFAULT_TELEGRAM_CHAT_ID, StatementPdfRunner
from app.shared.payment_resolver import _get_canonical_methods

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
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
        known_projects = sorted(set(["日常", "社團"] + list(opts.get("projects") or [])))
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
        projects = sorted(set(["日常", "社團"] + list(opts.get("projects") or [])))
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
            stmts = runner.list_recent_statements(days=days, source_id=source_id)
            return jsonify({"status": "ok", "statements": stmts, "runs": runner.list_runs(limit=30)})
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

    @app.get("/api/candidates")
    def api_candidates_list():
        scanner = GmailExpenseScanner(db_path=db_path)
        limit = max(1, min(100, int(request.args.get("limit") or 40)))
        return jsonify({"status": "ok", "candidates": scanner.list_pending_candidates(limit=limit)})

    @app.post("/api/candidates/<int:candidate_id>/book")
    def api_candidates_book(candidate_id: int):
        scanner = GmailExpenseScanner(db_path=db_path)
        body = request.get_json(silent=True) or {}
        payment_method = str(body.get("payment_method") or "").strip() or None
        book_mode = str(body.get("book_mode") or "").strip() or None
        res = scanner.book_candidate(
            candidate_id,
            user_id=os.getenv("TELEGRAM_CHAT_ID", DEFAULT_TELEGRAM_CHAT_ID),
            payment_method=payment_method,
            book_mode=book_mode,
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
        return jsonify({"status": "ok", "invoices": importer.list_invoices(limit=limit)})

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
