# -*- coding: utf-8 -*-
"""Unit tests for local PDF decryption, attachment discovery, and DBS card config."""

from __future__ import annotations

import io
import json
import sqlite3
from unittest.mock import patch

from pypdf import PdfWriter

from app.dashboard_app import create_dashboard_app
from app.services.statement_pdf_runner import (
    StatementPdfRunner,
    compute_statement_line_totals,
    decrypt_pdf_bytes,
    find_matching_notion_statements,
    find_pdf_attachments,
    infer_period_from_metadata,
    map_card_hint_with_section_map,
    normalize_billing_summary,
    pick_best_pdf_attachment,
)
from app.shared.credit_card_config import get_bank_config


def _make_encrypted_pdf(password: str | None) -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    if password:
        writer.encrypt(password)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_decrypt_pdf_bytes_encrypted_and_plain():
    plain_pdf = _make_encrypted_pdf(None)
    r_plain = decrypt_pdf_bytes(plain_pdf, [])
    assert r_plain["status"] == "not_encrypted"
    assert r_plain["page_count"] == 1

    enc_pdf = _make_encrypted_pdf("A123456789")
    assert decrypt_pdf_bytes(enc_pdf, [])["status"] == "no_password_configured"
    assert decrypt_pdf_bytes(enc_pdf, ["WRONG"])["status"] == "wrong_password"
    r_ok = decrypt_pdf_bytes(enc_pdf, ["WRONG", "A123456789"])
    assert r_ok["status"] == "unlocked"
    assert r_ok["page_count"] == 1


def test_find_and_pick_best_pdf_attachment():
    payload = {
        "parts": [
            {
                "filename": "TSB_PaymentSlip_202611.pdf",
                "mimeType": "application/octet-stream",
                "body": {"attachmentId": "att-slip", "size": 10000},
            },
            {
                "filename": "TSB_Creditcard_Estatement_202611.pdf",
                "mimeType": "application/octet-stream",
                "body": {"attachmentId": "att-stmt", "size": 400000},
            },
        ]
    }
    atts = find_pdf_attachments(payload)
    assert len(atts) == 2
    best = pick_best_pdf_attachment(atts, "TSB_Creditcard")
    assert best is not None and best["attachment_id"] == "att-stmt"


def test_infer_period_from_metadata():
    assert infer_period_from_metadata("台新信用卡帳單", "TSB_Creditcard_Estatement_202611.pdf") == "2026-11"
    assert infer_period_from_metadata("台新銀行綜合對帳單 2026年9月份", "電子對帳單.pdf") == "2026-09"
    assert infer_period_from_metadata("合作金庫對帳單", "綜合對帳單115年10月.pdf") == "2026-10"
    assert infer_period_from_metadata("聯邦帳單", "UBOT_Estatement_11511.pdf") == "2026-11"


def test_taishin_richart_card_section_mapping():
    cfg = get_bank_config("台新")
    assert cfg is not None
    assert (
        map_card_hint_with_section_map(
            "Richart卡(原FlyGo鈦金商務) (卡號末四碼:3900)",
            cfg.statement_section_map,
            cfg.payment_methods_default,
        )
        == "FlyGo 信用卡"
    )
    assert (
        map_card_hint_with_section_map(
            "Richart卡(原@GoGoicash御璽) (卡號末四碼:1234)",
            cfg.statement_section_map,
            cfg.payment_methods_default,
        )
        == "台新狗卡"
    )
    assert (
        map_card_hint_with_section_map("3900", cfg.statement_section_map, cfg.payment_methods_default)
        == "FlyGo 信用卡"
    )


def test_find_matching_notion_statements_catches_duplicates():
    existing = [
        {"page_id": "p1", "title": "華南 2026-11", "bank": "華南", "statement_id": "huanan-2026-11-20261206-102455"},
        {"page_id": "p2", "title": "台新 2026-10", "bank": "富邦", "statement_id": "fubon-2026-10-20261109-205239"},
    ]
    assert len(find_matching_notion_statements(existing, bank="華南", bank_key="huanan", period="2026-11")) == 1
    assert len(find_matching_notion_statements(existing, bank="富邦", bank_key="fubon", period="2026-10")) == 1
    assert len(find_matching_notion_statements(existing, bank="台新", bank_key="taishin", period="2026-11")) == 0


def test_dbs_bank_config_supported():
    cfg = get_bank_config("星展")
    assert cfg is not None
    assert cfg.bank_key == "dbs"
    assert "星展永續卡" in cfg.payment_methods_default
    assert get_bank_config("DBS").bank_key == "dbs"


def test_normalize_billing_summary_and_line_totals():
    bs = normalize_billing_summary(
        {
            "total_due": "NT$12,345",
            "minimum_payment": "1,235",
            "due_date": "115/12/20",
            "statement_date": "2026/12/05",
            "previous_balance": "8,000",
            "payment_received": "-8,000",
            "new_charges_total": "12,345",
        }
    )
    assert bs["total_due"] == 12345.0
    assert bs["minimum_payment"] == 1235.0
    assert bs["due_date"] == "2026-12-20"
    assert bs["statement_date"] == "2026-12-05"

    totals = compute_statement_line_totals(
        [
            {"description": "上期繳款已入帳", "twd_amount": -8000},
            {"description": "COSTCO 內湖", "twd_amount": 3200},
            {"description": "全家便利商店", "twd_amount": 145},
            {"description": "現金回饋折抵", "twd_amount": -50},
        ]
    )
    assert totals["charges_total"] == 3345.0
    assert totals["credits_total"] == -50.0
    assert totals["net_lines_total"] == 3295.0
    assert totals["payment_ack_total"] == -8000.0

    # DBS prior-month payment line should count in payment_ack_total, not credits_total
    dbs_totals = compute_statement_line_totals(
        [{"description": "ATM/網路繳款/本行帳戶繳款", "twd_amount": -400}]
    )
    assert dbs_totals["charges_total"] == 0.0
    assert dbs_totals["credits_total"] == 0.0
    assert dbs_totals["net_lines_total"] == 0.0
    assert dbs_totals["payment_ack_total"] == -400.0

    # Cashback mentioning 代扣繳 MUST remain in credits_total, not payment_ack_total
    cb_totals = compute_statement_line_totals(
        [{"description": "刷卡現金回饋-聯邦綠卡生活代扣繳回饋", "twd_amount": -23}]
    )
    assert cb_totals["credits_total"] == -23.0
    assert cb_totals["payment_ack_total"] == 0.0


def _fake_notion_line(
    page_id: str,
    *,
    date_s: str,
    desc: str,
    twd: float,
    status: str,
    payment: str = "富邦 Costco",
    currency: str = "TWD",
    foreign_amt: float | None = None,
    is_fee: bool = False,
    linked_ids: list[str] | None = None,
    stmt_page_id: str = "stmt-page-1",
) -> dict:
    return {
        "id": page_id,
        "properties": {
            "Name": {"title": [{"plain_text": desc[:40]}]},
            "消費明細": {"rich_text": [{"plain_text": desc}]},
            "消費日": {"date": {"start": date_s}},
            "入帳起息日": {"date": {"start": date_s}},
            "新臺幣金額": {"number": twd},
            "幣別": {"select": {"name": currency}},
            "外幣金額": {"number": foreign_amt},
            "付款方式": {"select": {"name": payment}},
            "是否手續費": {"checkbox": is_fee},
            "對帳狀態": {"select": {"name": status}},
            "對應帳目": {"relation": [{"id": x} for x in (linked_ids or [])]},
            "所屬帳單": {"relation": [{"id": stmt_page_id}]},
        },
    }


def test_statement_details_and_line_actions(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    db_path = tmp_path / "ledger.db"
    runner = StatementPdfRunner(db_path=db_path, api_key="test-key")

    # Seed local SQLite transactions (including two same-amount candidates for ambiguous line + one batch)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            INSERT INTO transactions (
                page_id, transaction_id, batch_id, date, year_month, item,
                currency, original_amount, fx_rate, fee, twd_amount,
                category, category_l1, category_l2, project, payment_method,
                necessity, tx_type, advance_status, counterparty, detail, note, last_edited_time, archived
            ) VALUES
            ('led-1', 'tx-1', '', '2026-11-10', '2026-11', 'Costco 食品', 'TWD', 1200, 1, 0, 1200, '飲食/食材', '飲食', '飲食/食材', '日常', '富邦 Costco', '必要日常支出', '支出', '無', '', '', '', '2026-11-10', 0),
            ('led-2', 'tx-2', '', '2026-11-11', '2026-11', 'Costco 日用品', 'TWD', 1200, 1, 0, 1200, '購物/日用品', '購物', '購物/日用品', '日常', '富邦 Costco', '必要日常支出', '支出', '無', '', '', '', '2026-11-11', 0),
            ('led-m', 'tx-m', '', '2026-11-05', '2026-11', '加油', 'TWD', 900, 1, 0, 900, '交通/加油', '交通', '交通/加油', '日常', '富邦 Costco', '必要日常支出', '支出', '無', '', '', '', '2026-11-05', 0)
            """
        )

    cand_id = runner.scanner.create_manual_candidate(
        {
            "message_id": "stmt:m1:0",
            "date": "2026-11-15",
            "time": None,
            "item": "星巴克",
            "currency": "TWD",
            "original_amount": 165,
            "twd_estimate": 165,
            "payment_method": "富邦 Costco",
            "category": "飲食/飲料",
            "necessity": "療癒性支出",
            "project": "日常",
            "tx_type": "支出",
            "detail": "富邦 2026-11 帳單未匹配",
            "sender": "富邦信用卡",
            "subject": "富邦帳單",
            "source_kind": "statement_pdf",
        }
    )

    runner._save_run(
        message_id="msg-fubon-11",
        source_id="fubon_cc",
        bank="富邦",
        kind="credit_card",
        period="2026-11",
        filename="2026年11月信用卡帳單.pdf",
        statement_id="fubon-2026-11-test",
        status="ok",
        lines_total=4,
        matched=1,
        ambiguous=1,
        unmatched=1,
        candidates_created=1,
        summary={
            "statement_page_id": "stmt-page-1",
            "billing_summary": {"total_due": 2265.0, "due_date": "2026-12-15"},
        },
    )

    fake_rows = [
        _fake_notion_line("line-prop", date_s="2026-11-10", desc="好市多內湖店", twd=1200, status="proposed"),
        _fake_notion_line("line-unm", date_s="2026-11-15", desc="STARBUCKS TAIPEI", twd=165, status="unmatched"),
        _fake_notion_line("line-m", date_s="2026-11-05", desc="中油加油站", twd=900, status="matched", linked_ids=["led-m"]),
        _fake_notion_line("line-ack", date_s="2026-11-02", desc="上期繳款已入帳", twd=-5000, status="ignored"),
    ]

    with patch("app.services.statement_pdf_runner._fetch_statement_lines", return_value=fake_rows):
        details = runner.get_statement_details(statement_id="fubon-2026-11-test")

    assert details["status"] == "ok"
    assert details["billing_summary"]["total_due"] == 2265.0
    assert details["billing_summary"]["due_date"] == "2026-12-15"
    assert details["computed_totals"]["net_lines_total"] == 2265.0
    assert details["computed_totals"]["payment_ack_total"] == -5000.0
    assert details["counts"] == {"lines_total": 4, "matched": 1, "ambiguous": 1, "unmatched": 1, "ignored": 1}

    by_pid = {ln["page_id"]: ln for ln in details["lines"]}
    assert len(by_pid["line-prop"]["suggested_ledgers"]) == 2
    assert by_pid["line-unm"]["candidate_id"] == cand_id
    assert by_pid["line-unm"]["suggested_item"] == "星巴克"
    assert by_pid["line-m"]["linked_ledgers"][0]["item"] == "加油"

    # Test ignore + link + reopen + dashboard endpoints
    app = create_dashboard_app(db_path=db_path)
    client = app.test_client()

    r_page = client.get("/statements")
    assert r_page.status_code == 200
    assert "stmtReviewCard" in r_page.get_data(as_text=True)

    with (
        patch("app.services.statement_pdf_runner._notion_patch_page") as mock_patch,
        patch("app.services.statement_pdf_runner._fetch_statement_lines", return_value=fake_rows),
    ):
        r_ign = client.post(
            "/api/statements/lines/line-unm/ignore",
            json={"statement_id": "fubon-2026-11-test", "candidate_id": cand_id},
        )
        assert r_ign.status_code == 200
        assert r_ign.get_json()["new_status"] == "ignored"
        mock_patch.assert_called_once_with("line-unm", {"對帳狀態": {"select": {"name": "ignored"}}})
        assert runner.scanner.get_candidate(cand_id)["status"] == "ignored"

    with (
        patch("app.services.statement_pdf_runner._link_statement_line_to_ledger") as mock_link,
        patch("app.services.statement_pdf_runner._fetch_statement_lines", return_value=fake_rows),
    ):
        r_lnk = client.post(
            "/api/statements/lines/line-prop/link",
            json={
                "ledger_page_ids": ["led-1"],
                "statement_id": "fubon-2026-11-test",
                "statement_page_id": "stmt-page-1",
            },
        )
        assert r_lnk.status_code == 200
        assert r_lnk.get_json()["new_status"] == "matched"
        mock_link.assert_called_once_with(
            line_page_id="line-prop",
            ledger_page_ids=["led-1"],
            statement_page_id="stmt-page-1",
        )

    with (
        patch("app.services.statement_pdf_runner._notion_get_page", return_value=fake_rows[1]),
        patch("app.services.statement_pdf_runner.send_to_webhook", return_value=True),
        patch("app.services.statement_pdf_runner._best_effort_sync_local_cache"),
        patch("app.services.statement_pdf_runner._fetch_ledger_page_ids_by_transaction_ids", return_value=["led-new"]),
        patch("app.services.statement_pdf_runner._link_statement_line_to_ledger") as mock_link2,
        patch("app.services.statement_pdf_runner._fetch_statement_lines", return_value=fake_rows),
    ):
        r_book = client.post(
            "/api/statements/lines/line-unm/book",
            json={
                "item": "星巴克拿鐵",
                "category": "家庭/雜項",
                "payment_method": "富邦 Costco",
                "necessity": "療癒性支出",
                "statement_id": "fubon-2026-11-test",
                "statement_page_id": "stmt-page-1",
            },
        )
        assert r_book.status_code == 200
        body_book = r_book.get_json()
        assert body_book["status"] == "ok"
        assert body_book["new_status"] == "matched"
        mock_link2.assert_called_once_with(
            line_page_id="line-unm",
            ledger_page_ids=["led-new"],
            statement_page_id="stmt-page-1",
        )

    # Test historical CC statement query (merges SQLite runs + Notion-only past statements, supports period/bank filters)
    notion_hist = [
        {
            "page_id": "stmt-page-1",
            "title": "富邦 2026-11",
            "bank": "富邦",
            "statement_id": "fubon-2026-11-test",
            "period": "2026-11",
            "imported_at": "2026-12-07T23:37:00+08:00",
            "note": "",
        },
        {
            "page_id": "stmt-page-old",
            "title": "台新 2026-10",
            "bank": "台新",
            "statement_id": "taishin-2026-10-20261105-100000",
            "period": "2026-10",
            "imported_at": "2026-11-05T10:00:00+08:00",
            "note": "",
        },
    ]
    with patch("app.services.statement_pdf_runner.list_existing_notion_statements", return_value=notion_hist):
        r_hist_all = client.get("/api/statements/history")
        assert r_hist_all.status_code == 200
        h_all = r_hist_all.get_json()
        assert h_all["periods"] == ["2026-11", "2026-10"]
        assert h_all["banks"] == ["台新", "富邦"]
        assert len(h_all["statements"]) == 2

        r_hist_oct = client.get("/api/statements/history?period=2026-10")
        h_oct = r_hist_oct.get_json()
        assert len(h_oct["statements"]) == 1
        assert h_oct["statements"][0]["statement_id"] == "taishin-2026-10-20261105-100000"
        assert h_oct["statements"][0]["has_local_run"] is False

    # Test rerun reconcile without duplicating PDF import
    updated_rows = [
        _fake_notion_line("line-prop", date_s="2026-11-10", desc="好市多內湖店", twd=1200, status="matched", linked_ids=["led-1"]),
        _fake_notion_line("line-unm", date_s="2026-11-15", desc="STARBUCKS TAIPEI", twd=165, status="matched", linked_ids=["led-2"]),
        _fake_notion_line("line-m", date_s="2026-11-05", desc="中油加油站", twd=900, status="matched", linked_ids=["led-m"]),
        _fake_notion_line("line-ack", date_s="2026-11-02", desc="上期繳款已入帳", twd=-5000, status="ignored"),
    ]
    with (
        patch("app.services.statement_pdf_runner.reconcile_statement") as mock_rec,
        patch("app.services.statement_pdf_runner._fetch_statement_lines", return_value=updated_rows),
        patch("app.services.local_ledger.LocalLedger.sync_from_notion") as mock_sync,
    ):
        r_rerun = client.post(
            "/api/statements/fubon-2026-11-test/rerun",
            json={"bank": "富邦", "period": "2026-11"},
        )
        assert r_rerun.status_code == 200
        body_rerun = r_rerun.get_json()
        assert body_rerun["rerun"] is True
        assert body_rerun["counts"]["matched"] == 3
        assert body_rerun["counts"]["ambiguous"] == 0
        assert body_rerun["counts"]["unmatched"] == 0
        mock_sync.assert_called_once_with(full=False)
        mock_rec.assert_called_once()
        assert mock_rec.call_args.kwargs["statement_id"] == "fubon-2026-11-test"
        assert mock_rec.call_args.kwargs["bank"] == "富邦"

    # Test link_statement_line rejects deleted/archived Notion page and archives it locally
    with patch("app.services.statement_pdf_runner._notion_get_page", return_value={"id": "led-2", "archived": True}):
        r_dead = client.post(
            "/api/statements/lines/line-prop/link",
            json={"ledger_page_ids": ["led-2"], "statement_id": "fubon-2026-11-test"},
        )
        assert r_dead.status_code == 400
        body_dead = r_dead.get_json()
        assert body_dead["archived_ledger_ids"] == ["led-2"]
        with sqlite3.connect(str(db_path)) as conn:
            arch_flag = conn.execute("SELECT archived FROM transactions WHERE page_id = 'led-2'").fetchone()[0]
            assert arch_flag == 1


def test_sync_date_range_prunes_deleted_notion_pages(tmp_path):
    from unittest.mock import MagicMock
    from app.services.local_ledger import LocalLedger

    db_path = tmp_path / "ledger.db"
    ledger = LocalLedger(db_path)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            INSERT INTO transactions (
                page_id, transaction_id, batch_id, date, year_month, item,
                currency, original_amount, fx_rate, fee, twd_amount,
                category, category_l1, category_l2, project, payment_method,
                necessity, tx_type, advance_status, counterparty, detail, note, last_edited_time, archived
            ) VALUES
            ('keep-in-range', 'tx-a', '', '2026-11-10', '2026-11', '保留消費', 'TWD', 500, 1, 0, 500, '飲食/外食', '飲食', '飲食/外食', '日常', '富邦 Costco', '必要日常支出', '支出', '無', '', '', '', '2026-11-10', 0),
            ('deleted-in-notion', 'tx-b', '', '2026-11-11', '2026-11', '已刪除消費', 'TWD', 500, 1, 0, 500, '飲食/外食', '飲食', '飲食/外食', '日常', '富邦 Costco', '必要日常支出', '支出', '無', '', '', '', '2026-11-11', 0),
            ('outside-range', 'tx-c', '', '2026-10-01', '2026-10', '上月消費', 'TWD', 300, 1, 0, 300, '飲食/外食', '飲食', '飲食/外食', '日常', '富邦 Costco', '必要日常支出', '支出', '無', '', '', '', '2026-10-01', 0)
            """
        )

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "has_more": False,
        "results": [
            {
                "id": "keep-in-range",
                "archived": False,
                "last_edited_time": "2026-12-08T00:00:00.000Z",
                "properties": {
                    "品項": {"title": [{"plain_text": "保留消費"}]},
                    "日期": {"date": {"start": "2026-11-10"}},
                    "原幣別": {"select": {"name": "TWD"}},
                    "原幣金額": {"number": 500},
                    "匯率": {"number": 1},
                    "付款方式": {"select": {"name": "富邦 Costco"}},
                    "分類": {"select": {"name": "飲食/外食"}},
                    "專案": {"select": {"name": "日常"}},
                    "必要性": {"select": {"name": "必要日常支出"}},
                    "交易類型": {"select": {"name": "支出"}},
                    "交易ID": {"rich_text": [{"plain_text": "tx-a"}]},
                },
            }
        ],
    }

    with patch("app.services.local_ledger.requests.post", return_value=mock_resp):
        res = ledger.sync_date_range_from_notion(
            start_date="2026-11-05",
            end_date="2026-11-20",
            token="test-tok",
            database_id="test-db",
        )

    assert res["archived_removed"] == 1
    with sqlite3.connect(str(db_path)) as conn:
        rows = dict(conn.execute("SELECT page_id, archived FROM transactions").fetchall())
    assert rows["keep-in-range"] == 0
    assert rows["deleted-in-notion"] == 1
    assert rows["outside-range"] == 0


def test_book_statement_bill_payment_dual_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    db_path = tmp_path / "ledger.db"
    runner = StatementPdfRunner(db_path=db_path, api_key="test-key")
    runner._save_run(
        message_id="msg-fb-pay",
        source_id="fubon_cc",
        bank="富邦",
        kind="credit_card",
        period="2026-11",
        filename="2026年11月信用卡帳單.pdf",
        statement_id="fubon-2026-11-paytest",
        status="ok",
        lines_total=2,
        matched=2,
        ambiguous=0,
        unmatched=0,
        candidates_created=0,
        summary={"billing_summary": {"total_due": 8857.0, "due_date": "2026-12-15"}},
    )

    app = create_dashboard_app(db_path=db_path)
    client = app.test_client()

    captured_entries = []

    def fake_send_multi(entries, user_id=None):
        captured_entries.extend(entries)
        return len(entries), 0

    with (
        patch("app.services.statement_pdf_runner.send_multiple_webhooks", side_effect=fake_send_multi),
        patch("app.services.statement_pdf_runner._best_effort_sync_local_cache"),
    ):
        resp = client.post(
            "/api/statements/fubon-2026-11-paytest/pay-bill",
            json={"amount": 8857, "date": "2026-12-08"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["status"] == "ok"
        assert body["bill_payment"]["payer_account"] == "合庫"
        assert body["bill_payment"]["target_card"] == "富邦 Costco"
        assert body["bill_payment"]["amount"] == 8857.0

    assert len(captured_entries) == 2
    e1, e2 = captured_entries
    assert e1.付款方式 == "合庫"
    assert e1.交易類型 == "轉帳"
    assert e1.分類 == "系統/繳卡費"
    assert e1.必要性 == "N/A"
    assert e1.原幣金額 == 8857.0
    assert e1.品項 == "合庫繳富邦信用卡費"

    assert e2.付款方式 == "富邦 Costco"
    assert e2.交易類型 == "收入"
    assert e2.分類 == "系統/繳卡費"
    assert e2.必要性 == "N/A"
    assert e2.原幣金額 == 8857.0
    # Shared batch prefix on transaction_id
    assert e1.交易ID.rsplit("-", 1)[0] == e2.交易ID.rsplit("-", 1)[0]

    # Verify bill_payment is persisted and returned by get_statement_details
    with (
        patch("app.services.statement_pdf_runner._fetch_statement_lines", return_value=[]),
        patch("app.services.local_ledger.LocalLedger.sync_date_range_from_notion"),
    ):
        r_det = client.get("/api/statements/fubon-2026-11-paytest/details")
        assert r_det.status_code == 200
        det = r_det.get_json()
        assert det["default_target_card"] == "富邦 Costco"
        assert det["bill_payment"]["amount"] == 8857.0
        assert det["bill_payment"]["payer_account"] == "合庫"


def test_recent_statements_sqlite_cache_and_mark_completed(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    db_path = tmp_path / "ledger.db"
    runner = StatementPdfRunner(db_path=db_path, api_key="test-key")

    runner._save_recent_statements_cache(
        days=50,
        fetched_at="2099-01-01T10:00:00+08:00",
        items=[
            {
                "source_id": "dbs_cc",
                "bank": "星展",
                "kind": "credit_card",
                "label": "星展銀行信用卡",
                "message_id": "msg-dbs-11",
                "period": "2026-11",
                "filename": "dbs_202611.pdf",
                "notion_existing": [],
            }
        ],
    )
    cached = runner.get_cached_recent_statements(days=50, max_age_seconds=1800)
    assert cached is not None
    assert len(cached["statements"]) == 1
    assert cached["statements"][0]["run"] is None

    # Mark unprocessed statement completed via dashboard API
    app = create_dashboard_app(db_path=db_path)
    client = app.test_client()
    r_done = client.post(
        "/api/statements/mark-completed",
        json={
            "source_id": "dbs_cc",
            "message_id": "msg-dbs-11",
            "bank": "星展",
            "period": "2026-11",
            "filename": "dbs_202611.pdf",
            "completed": True,
        },
    )
    assert r_done.status_code == 200
    assert r_done.get_json()["run"]["status"] == "completed"

    # Cached recent statements now overlay fresh run status == completed
    cached2 = runner.get_cached_recent_statements(days=50, max_age_seconds=1800)
    assert cached2 is not None
    assert cached2["statements"][0]["run"]["status"] == "completed"

    # Unmark completed deletes placeholder run
    r_undone = client.post(
        "/api/statements/mark-completed",
        json={"message_id": "msg-dbs-11", "completed": False},
    )
    assert r_undone.status_code == 200
    cached3 = runner.get_cached_recent_statements(days=50, max_age_seconds=1800)
    assert cached3 is not None
    assert cached3["statements"][0]["run"] is None
