# -*- coding: utf-8 -*-

from pathlib import Path

from app.services.local_ledger import LocalLedger, parse_notion_page, split_category_levels
from app.services.report_renderer import format_telegram_summary, render_report_png


def test_split_category_levels() -> None:
    assert split_category_levels("家庭/餐飲/早餐") == ("家庭", "家庭/餐飲")
    assert split_category_levels("個人/用品") == ("個人", "個人/用品")
    assert split_category_levels("訂閱服務") == ("訂閱服務", "訂閱服務")
    assert split_category_levels("") == ("未分類", "未分類")


def test_parse_notion_page_and_monthly_analytics(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    ledger = LocalLedger(db_path)

    sample_pages = [
        {
            "id": "p1",
            "archived": False,
            "last_edited_time": "2026-11-05T10:00:00Z",
            "properties": {
                "品項": {"title": [{"plain_text": "水煎包"}]},
                "日期": {"date": {"start": "2026-11-05"}},
                "原幣別": {"select": {"name": "TWD"}},
                "原幣金額": {"number": 120},
                "匯率": {"number": 1.0},
                "分類": {"select": {"name": "家庭/餐飲/早餐"}},
                "專案": {"select": {"name": "日常"}},
                "付款方式": {"select": {"name": "現金"}},
                "必要性": {"select": {"name": "必要日常支出"}},
                "交易類型": {"select": {"name": "支出"}},
                "代墊狀態": {"select": {"name": "無"}},
                "交易ID": {"rich_text": [{"plain_text": "20261105-080000"}]},
            },
        },
        {
            "id": "p2",
            "archived": False,
            "last_edited_time": "2026-11-10T10:00:00Z",
            "properties": {
                "品項": {"title": [{"plain_text": "拿鐵"}]},
                "日期": {"date": {"start": "2026-11-10"}},
                "原幣別": {"select": {"name": "TWD"}},
                "原幣金額": {"number": 180},
                "匯率": {"number": 1.0},
                "分類": {"select": {"name": "家庭/飲品"}},
                "專案": {"select": {"name": "日常"}},
                "付款方式": {"select": {"name": "台新狗卡"}},
                "必要性": {"select": {"name": "想吃想買但合理"}},
                "交易類型": {"select": {"name": "支出"}},
                "代墊狀態": {"select": {"name": "無"}},
                "交易ID": {"rich_text": [{"plain_text": "20261110-100000"}]},
            },
        },
        {
            "id": "p3",
            "archived": False,
            "last_edited_time": "2026-11-12T10:00:00Z",
            "properties": {
                "品項": {"title": [{"plain_text": "繳卡費"}]},
                "日期": {"date": {"start": "2026-11-12"}},
                "原幣別": {"select": {"name": "TWD"}},
                "原幣金額": {"number": 8000},
                "匯率": {"number": 1.0},
                "分類": {"select": {"name": "系統/繳卡費"}},
                "專案": {"select": {"name": "日常"}},
                "付款方式": {"select": {"name": "合庫"}},
                "必要性": {"select": {"name": "N/A"}},
                "交易類型": {"select": {"name": "支出"}},
                "代墊狀態": {"select": {"name": "無"}},
                "交易ID": {"rich_text": [{"plain_text": "20261112-100000"}]},
            },
        },
        {
            "id": "p3b",
            "archived": False,
            "last_edited_time": "2026-11-13T10:00:00Z",
            "properties": {
                "品項": {"title": [{"plain_text": "提款"}]},
                "日期": {"date": {"start": "2026-11-13"}},
                "原幣別": {"select": {"name": "TWD"}},
                "原幣金額": {"number": 12000},
                "匯率": {"number": 1.0},
                "分類": {"select": {"name": "系統/提款"}},
                "專案": {"select": {"name": "日常"}},
                "付款方式": {"select": {"name": "現金"}},
                "必要性": {"select": {"name": "N/A"}},
                "交易類型": {"select": {"name": "收入"}},
                "代墊狀態": {"select": {"name": "無"}},
                "交易ID": {"rich_text": [{"plain_text": "20261113-100000"}]},
            },
        },
        {
            "id": "p4",
            "archived": False,
            "last_edited_time": "2026-10-15T10:00:00Z",
            "properties": {
                "品項": {"title": [{"plain_text": "上月食材"}]},
                "日期": {"date": {"start": "2026-10-15"}},
                "原幣別": {"select": {"name": "TWD"}},
                "原幣金額": {"number": 200},
                "匯率": {"number": 1.0},
                "分類": {"select": {"name": "家庭/食材"}},
                "專案": {"select": {"name": "日常"}},
                "付款方式": {"select": {"name": "現金"}},
                "必要性": {"select": {"name": "必要日常支出"}},
                "交易類型": {"select": {"name": "支出"}},
                "代墊狀態": {"select": {"name": "無"}},
                "交易ID": {"rich_text": [{"plain_text": "20261015-100000"}]},
            },
        },
    ]

    ledger.upsert_rows(parse_notion_page(p) for p in sample_pages)

    summary = ledger.get_monthly_summary("2026-11")
    # Card payment (8000) and cash withdrawal income leg (12000) must be excluded
    assert summary["total_expense"] == 300
    assert summary["total_income"] == 0
    assert summary["expense_count"] == 2
    assert summary["prev_expense"] == 200
    assert summary["mom_pct"] == 50.0

    trend = ledger.get_monthly_trend(end_month="2026-11", months=6)
    assert len(trend) == 6
    assert trend[-1]["year_month"] == "2026-11"
    assert trend[-1]["expense"] == 300
    assert trend[-2]["year_month"] == "2026-10"
    assert trend[-2]["expense"] == 200

    # Render PNG report
    out_png = tmp_path / "report.png"
    rendered = render_report_png(summary, trend, out_png)
    assert rendered.exists()
    assert rendered.stat().st_size > 10_000

    caption = format_telegram_summary(summary)
    assert "NT$300" in caption
    assert "家庭/飲品" in caption


def test_dashboard_flask_endpoints(tmp_path: Path) -> None:
    from app.dashboard_app import create_dashboard_app

    db_path = tmp_path / "dash.db"
    ledger = LocalLedger(db_path)
    ledger.upsert_rows(
        [
            {
                "page_id": "d1",
                "transaction_id": "20261105-090000",
                "batch_id": "",
                "date": "2026-11-05",
                "year_month": "2026-11",
                "item": "美式咖啡",
                "currency": "TWD",
                "original_amount": 95.0,
                "fx_rate": 1.0,
                "fee": 0.0,
                "twd_amount": 95.0,
                "category": "家庭/飲品",
                "category_l1": "家庭",
                "category_l2": "家庭/飲品",
                "project": "日常",
                "payment_method": "台新狗卡",
                "necessity": "想吃想買但合理",
                "tx_type": "支出",
                "advance_status": "無",
                "counterparty": "",
                "detail": "",
                "note": "",
                "last_edited_time": "2026-11-05T09:00:00Z",
                "archived": 0,
            }
        ]
    )

    app = create_dashboard_app(db_path)
    client = app.test_client()

    assert client.get("/").status_code == 200
    meta = client.get("/api/meta").get_json()
    assert meta["status"] == "ok"
    assert "2026-11" in meta["options"]["months"]

    summary = client.get("/api/summary?month=2026-11").get_json()
    assert summary["summary"]["total_expense"] == 95

    txs = client.get("/api/transactions?month=2026-11&q=咖啡").get_json()
    assert txs["result"]["total_count"] == 1
    assert txs["result"]["items"][0]["item"] == "美式咖啡"

    png_resp = client.get("/api/chart.png?month=2026-11")
    assert png_resp.status_code == 200
    assert png_resp.mimetype == "image/png"
    assert len(png_resp.data) > 10_000


def test_reporting_scopes_exclude_company_and_custodial_accounts(tmp_path: Path) -> None:
    from app.shared.payment_resolver import normalize_payment_method

    assert normalize_payment_method("社團帳戶") == "合庫-社團"
    assert normalize_payment_method("合庫-社團") == "合庫-社團"
    assert normalize_payment_method("合庫-家人") == "合庫-家人"

    ledger = LocalLedger(tmp_path / "scopes.db")
    ledger.upsert_rows(
        [
            {
                "page_id": "s1",
                "transaction_id": "20261202-01",
                "batch_id": "",
                "date": "2026-12-02",
                "year_month": "2026-12",
                "item": "眼鏡",
                "currency": "TWD",
                "original_amount": 6000.0,
                "fx_rate": 1.0,
                "fee": 0.0,
                "twd_amount": 6000.0,
                "category": "個人/用品",
                "category_l1": "個人",
                "category_l2": "個人/用品",
                "project": "日常",
                "payment_method": "台新狗卡",
                "necessity": "必要日常支出",
                "tx_type": "支出",
                "advance_status": "無",
                "counterparty": "",
                "detail": "",
                "note": "",
                "last_edited_time": "2026-12-02T10:00:00Z",
                "archived": 0,
            },
            {
                "page_id": "s2",
                "transaction_id": "20261202-02",
                "batch_id": "",
                "date": "2026-12-02",
                "year_month": "2026-12",
                "item": "社團課程費",
                "currency": "TWD",
                "original_amount": 10000.0,
                "fx_rate": 1.0,
                "fee": 0.0,
                "twd_amount": 10000.0,
                "category": "教育/進修",
                "category_l1": "教育",
                "category_l2": "教育/進修",
                "project": "日常",
                "payment_method": "合庫-社團",
                "necessity": "必要日常支出",
                "tx_type": "支出",
                "advance_status": "無",
                "counterparty": "",
                "detail": "",
                "note": "",
                "last_edited_time": "2026-12-02T11:00:00Z",
                "archived": 0,
            },
            {
                "page_id": "s3",
                "transaction_id": "20261202-03",
                "batch_id": "",
                "date": "2026-12-02",
                "year_month": "2026-12",
                "item": "幫妹轉費",
                "currency": "TWD",
                "original_amount": 5000.0,
                "fx_rate": 1.0,
                "fee": 0.0,
                "twd_amount": 5000.0,
                "category": "家庭/津貼",
                "category_l1": "家庭",
                "category_l2": "家庭/津貼",
                "project": "日常",
                "payment_method": "合庫-家人",
                "necessity": "必要日常支出",
                "tx_type": "支出",
                "advance_status": "無",
                "counterparty": "",
                "detail": "",
                "note": "",
                "last_edited_time": "2026-12-02T12:00:00Z",
                "archived": 0,
            },
        ]
    )

    personal = ledger.get_monthly_summary("2026-12", scope="personal")
    assert personal["total_expense"] == 6000
    assert personal["expense_count"] == 1

    club = ledger.get_monthly_summary("2026-12", scope="club")
    assert club["total_expense"] == 10000
    assert club["expense_count"] == 1

    all_scope = ledger.get_monthly_summary("2026-12", scope="all")
    assert all_scope["total_expense"] == 21000
    assert all_scope["expense_count"] == 3
