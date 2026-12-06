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
from app.services.local_ledger import LocalLedger, get_default_scope, list_reporting_scopes
from app.services.report_renderer import render_report_png

TAIPEI_TZ = ZoneInfo("Asia/Taipei")


def create_dashboard_app(db_path: str | Path | None = None) -> Flask:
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
