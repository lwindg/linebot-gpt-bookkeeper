# -*- coding: utf-8 -*-
"""Unit tests for Cloud Invoice CSV importer, discount roll-up, Uber Eats inclusion, and multi-split booking."""

from __future__ import annotations

from pathlib import Path

from app.services.invoice_importer import InvoiceImporter, format_invoice_items_brief, parse_invoice_csv

SAMPLE_CSV = """消費時間,發票號碼,店家名稱,賣方統編,消費品項,單價,個數,小計,總計,備註
2026/12/01 17:18:57,AB10000005,範例百貨股份有限公司,24721268,女性雜貨,6653,1,6653,6593,
2026/12/01 19:21:31,AB10000003,寶島光學科技股份有限公司寶島眼鏡範例分公司,16849868,隱形,1400,1,1400,1400,
2026/12/01 19:21:31,AB10000003,寶島光學科技股份有限公司寶島眼鏡範例分公司,16849868,折抵,0,1,0,,
2026/12/01 19:30:18,AB10000007,優食台灣股份有限公司,83076928,外送費,10,1,10,24,
2026/12/01 19:30:18,AB10000007,優食台灣股份有限公司,83076928,服務費和其他費用,49,1,49,,
2026/12/01 19:30:18,AB10000007,優食台灣股份有限公司,83076928,服務費優惠,-25,1,-25,,
2026/12/01 19:30:18,AB10000007,優食台灣股份有限公司,83076928,送餐優惠,-10,1,-10,,
2026/12/02 18:49:12,AB10000004,好市多股份有限公司範例分公司,53026887,艾惟諾保濕乳１Ｌ,369,1,369,1281,
2026/12/02 18:49:12,AB10000004,好市多股份有限公司範例分公司,53026887,身體保養回饋金,-80,1,-80,,
2026/12/02 18:49:12,AB10000004,好市多股份有限公司範例分公司,53026887,台灣去骨清雞腿真,525,1,525,,
2026/12/02 18:49:12,AB10000004,好市多股份有限公司範例分公司,53026887,義美全脂鮮奶2LX2,269,1,269,,
2026/12/02 18:49:12,AB10000004,好市多股份有限公司範例分公司,53026887,烤雞大腿4入,198,1,198,,
2026/12/04 01:38:00,AB10000006,"OpenAI OpCo, LLC",00649426,1 seat × ChatGPT Plus Subscription (at $20.00 / month),21,1,21,21,
"""


def test_parse_invoice_csv_unified_rules():
    invs = {x["invoice_no"]: x for x in parse_invoice_csv(SAMPLE_CSV)}
    assert len(invs) == 5

    # Rule 0: 0-dollar discount dropped
    baodao = invs["AB10000003"]
    assert len(baodao["items"]) == 1
    assert baodao["items"][0]["net_amount"] == 1400.0

    # Invoice-level coupon discount kept as standalone negative discount row (-60), sum == 6593
    honhui = invs["AB10000005"]
    assert honhui["total"] == 6593.0
    assert len(honhui["items"]) == 2
    assert honhui["items"][0]["net_amount"] == 6653.0
    assert honhui["items"][1]["net_amount"] == -60.0
    assert honhui["items"][1]["is_discount"] is True
    assert round(sum(it["net_amount"] for it in honhui["items"]), 2) == 6593.0

    # Uber Eats platform fee rolled up into 1 net 24 item
    uber = invs["AB10000007"]
    assert uber["is_platform_fee"] is True
    assert len(uber["items"]) == 1
    assert uber["items"][0]["net_amount"] == 24.0
    assert "-35" in uber["items"][0]["note"]

    # Costco -80 rebate rolled back into lotion (369 - 80 = 289), sum == 1281
    costco = invs["AB10000004"]
    assert len(costco["items"]) == 4
    assert costco["items"][0]["net_amount"] == 289.0
    assert "-80" in costco["items"][0]["note"]
    assert round(sum(it["net_amount"] for it in costco["items"]), 2) == 1281.0

    # OpenAI cross-border USD detection
    openai_inv = invs["AB10000006"]
    assert openai_inv["currency"] == "USD"
    assert openai_inv["total"] == 21.0


def test_invoice_importer_uber_inclusion_usd_and_multi_split_booking(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "inv_test.db"
    imp = InvoiceImporter(db_path=db_path, api_key="test-key")

    # Seed ledger: 12/01 Uber Eats 604, 12/02 眼鏡 6593, 12/02 隱形眼鏡 1400, 12/04 OpenAI USD 21 (NT$662)
    imp.ledger.upsert_rows(
        [
            {
                "page_id": "p1", "transaction_id": "20261201-193000", "batch_id": "", "date": "2026-12-01",
                "year_month": "2026-12", "item": "Uber Eats-開飯川食堂", "currency": "TWD",
                "original_amount": 604.0, "fx_rate": 1.0, "fee": 0.0, "twd_amount": 604.0,
                "category": "家庭/餐飲/晚餐", "category_l1": "家庭", "category_l2": "家庭/餐飲",
                "project": "日常", "payment_method": "大戶信用卡", "necessity": "必要日常支出",
                "tx_type": "支出", "advance_status": "無", "counterparty": "", "detail": "", "note": "",
                "last_edited_time": "2026-12-01T19:30:00Z", "archived": 0,
            },
            {
                "page_id": "p2", "transaction_id": "20261202-134524", "batch_id": "", "date": "2026-12-02",
                "year_month": "2026-12", "item": "眼鏡", "currency": "TWD",
                "original_amount": 6593.0, "fx_rate": 1.0, "fee": 0.0, "twd_amount": 6593.0,
                "category": "個人/用品", "category_l1": "個人", "category_l2": "個人/用品",
                "project": "日常", "payment_method": "台新狗卡", "necessity": "必要日常支出",
                "tx_type": "支出", "advance_status": "無", "counterparty": "", "detail": "", "note": "",
                "last_edited_time": "2026-12-02T13:45:24Z", "archived": 0,
            },
            {
                "page_id": "p3", "transaction_id": "20261202-134632", "batch_id": "", "date": "2026-12-02",
                "year_month": "2026-12", "item": "隱形眼鏡", "currency": "TWD",
                "original_amount": 1400.0, "fx_rate": 1.0, "fee": 0.0, "twd_amount": 1400.0,
                "category": "個人/用品", "category_l1": "個人", "category_l2": "個人/用品",
                "project": "日常", "payment_method": "台新狗卡", "necessity": "必要日常支出",
                "tx_type": "支出", "advance_status": "無", "counterparty": "", "detail": "", "note": "",
                "last_edited_time": "2026-12-02T13:46:32Z", "archived": 0,
            },
            {
                "page_id": "p4", "transaction_id": "20261204-013800", "batch_id": "", "date": "2026-12-04",
                "year_month": "2026-12", "item": "OPENAI *CHATGPT SUBSCR", "currency": "USD",
                "original_amount": 21.0, "fx_rate": 31.5, "fee": 0.0, "twd_amount": 662.0,
                "category": "系統/虛擬服務", "category_l1": "系統", "category_l2": "系統/虛擬服務",
                "project": "日常", "payment_method": "大戶信用卡", "necessity": "必要日常支出",
                "tx_type": "支出", "advance_status": "無", "counterparty": "", "detail": "", "note": "",
                "last_edited_time": "2026-12-04T01:38:00Z", "archived": 0,
            },
        ]
    )

    # Mock Gemini item classification for Costco 1281 (4 items -> 3 modes: per_item=4, by_category=2, merged=1)
    monkeypatch.setattr(
        imp,
        "_plan_entries_with_gemini",
        lambda inv: [
            {"品項": "艾惟諾保濕乳 1L", "金額": 289, "分類": "家庭/身體護理", "必要性": "必要日常支出", "明細說明": "原價369，回饋金-80", "is_discount": False},
            {"品項": "台灣去骨清雞腿", "金額": 525, "分類": "家庭/食材", "必要性": "必要日常支出", "明細說明": "", "is_discount": False},
            {"品項": "義美全脂鮮奶", "金額": 269, "分類": "家庭/食材", "必要性": "必要日常支出", "明細說明": "", "is_discount": False},
            {"品項": "烤雞大腿4入", "金額": 198, "分類": "家庭/食材", "必要性": "必要日常支出", "明細說明": "", "is_discount": False},
        ],
    )

    res = imp.import_csv(SAMPLE_CSV, dry_run=False, sync_ledger=False)
    assert res["total_invoices"] == 5
    assert res["matched_count"] == 3  # 宏匯 6593, 寶島 1400, OpenAI USD 21
    assert res["included_platform_count"] == 1  # Uber Eats 24 included in 604!
    assert res["unlogged_count"] == 1  # Only Costco 1281!
    assert res["candidates_created"] == 1

    # Verify 3-layer lookup finds Costco items for CC enrichment
    hits = imp.lookup_for_transaction(date_str="2026-12-02", twd_amount=1281.0)
    assert len(hits) == 1
    brief = format_invoice_items_brief(hits[0])
    assert "艾惟諾保濕乳" in brief and "289" in brief

    # Verify 1-tap booking with per_item (default) -> 4 entries sharing 1 batch_id
    cand_id = res["created_candidates"][0]["id"]
    captured = []
    monkeypatch.setattr("app.services.gmail_scanner.send_multiple_webhooks", lambda entries, user_id=None: (captured.extend(entries) or len(entries), 0))
    monkeypatch.setattr("app.services.gmail_scanner._best_effort_sync_local_cache", lambda entries: None)
    monkeypatch.setattr("app.services.gmail_scanner.KVStore.set", lambda self, k, v, ttl=None: True)

    bk_res = imp.scanner.book_candidate(cand_id, user_id="u1", payment_method="現金", book_mode="per_item")
    assert bk_res["status"] == "ok"
    assert len(captured) == 4
    assert sum(e.原幣金額 for e in captured) == 1281.0
    assert all(e.付款方式 == "現金" for e in captured)
    assert captured[0].日期 == "2026-12-02"
    assert captured[0].交易ID.startswith("20261202-1849")
    assert len({e.交易ID.rsplit("-", 1)[0] for e in captured}) == 1


def test_overlapping_csv_reimport_skips_ignored_booked_pending_and_reports_status(tmp_path: Path, monkeypatch):
    from app.dashboard_app import create_dashboard_app

    db_path = tmp_path / "inv_reimport.db"
    imp = InvoiceImporter(db_path=db_path, api_key="test-key")

    csv_round1 = """消費時間,發票號碼,店家名稱,賣方統編,消費品項,單價,個數,小計,總計,備註
2026/12/01 10:00:00,AA11111111,統一超商,22555003,A4影印,3,1,3,3,
2026/12/02 12:00:00,BB22222222,全家便利商店,23060248,拿鐵,55,1,55,55,
"""
    gemini_calls = []

    def fake_plan(inv):
        gemini_calls.append(inv["invoice_no"])
        return [
            {
                "品項": inv["items"][0]["name"],
                "金額": float(inv["total"]),
                "分類": "家庭/雜項",
                "必要性": "必要日常支出",
                "明細說明": "",
                "is_discount": False,
            }
        ]

    monkeypatch.setattr(imp, "_plan_entries_with_gemini", fake_plan)

    r1 = imp.import_csv(csv_round1, dry_run=False, sync_ledger=False)
    assert r1["total_invoices"] == 2
    assert r1["skipped_existing_count"] == 0
    assert r1["candidates_created"] == 2
    assert gemini_calls == ["AA11111111", "BB22222222"]

    # Ignore AA11111111; leave BB22222222 as pending
    aa_cand = [c for c in r1["created_candidates"] if c["message_id"] == "inv:AA11111111"][0]
    assert imp.scanner.ignore_candidate(aa_cand["id"])["status"] == "ok"

    # Round 2 overlaps both AA & BB + adds one brand new CC33333333
    csv_round2 = csv_round1 + "2026/12/05 18:00:00,CC33333333,星巴克,16097091,美式咖啡,115,1,115,115,\n"
    gemini_calls.clear()

    r2 = imp.import_csv(csv_round2, dry_run=False, sync_ledger=False)
    assert r2["total_invoices"] == 3
    assert r2["skipped_existing_count"] == 2  # AA (ignored) + BB (pending) both skipped!
    assert r2["new_invoices_count"] == 1
    assert r2["candidates_created"] == 1
    assert gemini_calls == ["CC33333333"]  # 0 wasted Gemini calls on AA or BB!

    # Verify AA11111111 kept its ignored status in DB (NOT overwritten to unlogged)
    by_no = {x["invoice_no"]: x for x in imp.list_invoices(limit=20)}
    assert by_no["AA11111111"]["match_status"] == "ignored"
    assert by_no["CC33333333"]["match_status"] == "unlogged"

    # Verify import_status and /api/invoices endpoint
    st = imp.get_import_status()
    assert st["total_stored"] == 3
    assert st["min_date"] == "2026-12-01"
    assert st["max_date"] == "2026-12-05"
    assert st["last_imported_at"] != ""

    dash = create_dashboard_app(db_path=db_path)
    api_res = dash.test_client().get("/api/invoices")
    assert api_res.status_code == 200
    payload = api_res.get_json()
    assert payload["import_status"]["total_stored"] == 3
    assert payload["import_status"]["max_date"] == "2026-12-05"
