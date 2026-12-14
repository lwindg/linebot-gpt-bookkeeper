# -*- coding: utf-8 -*-

from pathlib import Path

from app.services.gmail_scanner import (
    GmailExpenseScanner,
    format_candidate_message,
    should_skip_email,
)


def test_should_skip_noise_and_encrypted_pdf() -> None:
    assert should_skip_email("合作金庫行動網銀　成功登入通知", "您已於今日成功登入") is not None
    assert should_skip_email("永豐銀行信用卡 12月05日 消費通知", "本行消費彙整通知設定為PDF加密信件，請輸入預設密碼") == "skip_encrypted_pdf"
    assert should_skip_email("永豐銀行信用卡 12月04日 網路消費通知", "消費美元USD$ 21.00，約當台幣$ 692，商店名稱:OPENAI") is None


def test_gmail_scanner_dedupe_and_ignore(tmp_path: Path) -> None:
    db_path = tmp_path / "gmail_test.db"
    scanner = GmailExpenseScanner(db_path=db_path, api_key="test-key")

    # Seed an existing transaction in SQLite (NT$540 on 2026-12-03)
    scanner.ledger.upsert_rows(
        [
            {
                "page_id": "p1",
                "transaction_id": "20261203-170122-01",
                "batch_id": "",
                "date": "2026-12-03",
                "year_month": "2026-12",
                "item": "高鐵桃園到台中",
                "currency": "TWD",
                "original_amount": 540.0,
                "fx_rate": 1.0,
                "fee": 0.0,
                "twd_amount": 540.0,
                "category": "交通/車資",
                "category_l1": "交通",
                "category_l2": "交通/車資",
                "project": "日常",
                "payment_method": "台新狗卡",
                "necessity": "必要日常支出",
                "tx_type": "支出",
                "advance_status": "無",
                "counterparty": "",
                "detail": "",
                "note": "",
                "last_edited_time": "2026-12-03T17:01:22Z",
                "archived": 0,
            }
        ]
    )

    # Matching TWD amount within +/- 3 days -> already in ledger
    assert scanner._is_already_in_ledger(date_str="2026-12-03", currency="TWD", original_amount=540.0, twd_estimate=540.0) is True
    # Different amount -> NOT in ledger
    assert scanner._is_already_in_ledger(date_str="2026-12-04", currency="USD", original_amount=21.0, twd_estimate=692.0) is False

    # Insert & ignore candidate
    cid = scanner._insert_candidate(
        {
            "message_id": "m1",
            "date": "2026-12-04",
            "time": "01:38",
            "item": "OpenAI ChatGPT 訂閱",
            "currency": "USD",
            "original_amount": 21.0,
            "twd_estimate": 692.0,
            "payment_method": "大戶信用卡",
            "category": "系統/虛擬服務",
            "necessity": "想吃想買但合理",
            "project": "日常",
            "tx_type": "支出",
            "detail": "OPENAI *CHATGPT SUBSCR",
            "sender": "CardAuthService@sinopac.com",
            "subject": "永豐銀行信用卡 12月04日 網路消費通知",
        }
    )
    pending = scanner.list_pending_candidates()
    assert len(pending) == 1
    assert "USD 21" in format_candidate_message(pending[0])

    # Cross-email dedupe detects same USD 21 on 2026-12-04
    assert scanner._has_similar_pending_candidate(date_str="2026-12-04", currency="USD", original_amount=21.0, twd_estimate=685.0) is True

    ign = scanner.ignore_candidate(cid)
    assert ign["status"] == "ok"
    assert scanner.list_pending_candidates() == []


def test_self_transfer_dual_entry_booking(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "gmail_dual.db"
    scanner = GmailExpenseScanner(db_path=db_path, api_key="test-key")

    cid = scanner._insert_candidate(
        {
            "message_id": "m-xfer-1",
            "date": "2026-12-05",
            "time": "09:05",
            "item": "合庫 → 台新 Richart",
            "currency": "TWD",
            "original_amount": 10000.0,
            "twd_estimate": 10000.0,
            "payment_method": "合庫",
            "category": "系統/轉帳",
            "necessity": "N/A",
            "project": "日常",
            "tx_type": "轉帳",
            "detail": "每月 5 號定期轉帳",
            "sender": "TCB-BANK",
            "subject": "合作金庫行動網路銀行轉帳對帳單通知",
            "rule_id": "coop-to-richart",
            "rule_mode": "self_transfer",
            "target_account": "台新 Richart",
            "source_kind": "email",
        }
    )

    cand = scanner.get_candidate(cid)
    assert "雙分錄" in format_candidate_message(cand)

    captured_entries = []

    def fake_send_multiple(entries, user_id=None):
        captured_entries.extend(entries)
        return len(entries), 0

    monkeypatch.setattr("app.services.gmail_scanner.send_multiple_webhooks", fake_send_multiple)
    monkeypatch.setattr("app.services.gmail_scanner._best_effort_sync_local_cache", lambda entries: None)
    monkeypatch.setattr("app.services.gmail_scanner.KVStore.set", lambda self, k, v, ttl=None: True)

    res = scanner.book_candidate(cid, user_id="u1")
    assert res["status"] == "ok"
    assert "雙分錄" in res["message"]
    assert len(captured_entries) == 2
    assert captured_entries[0].交易類型 == "轉帳"
    assert captured_entries[0].付款方式 == "合庫"
    assert captured_entries[1].交易類型 == "收入"
    assert captured_entries[1].付款方式 == "台新 Richart"
    assert captured_entries[0].原幣金額 == 10000.0
    assert captured_entries[1].原幣金額 == 10000.0
    assert captured_entries[0].交易ID.rsplit("-", 1)[0] == captured_entries[1].交易ID.rsplit("-", 1)[0]


def test_check_missing_recurring_rules(tmp_path: Path) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    db_path = tmp_path / "gmail_missing.db"
    scanner = GmailExpenseScanner(db_path=db_path, api_key="test-key")
    rules = [
        {
            "id": "r-richart",
            "name": "合庫 → Richart",
            "enabled": True,
            "mode": "self_transfer",
            "source_account": "合庫",
            "target_account": "台新 Richart",
            "match_keywords": ["812", "1234"],
            "expected_day": 5,
            "expected_amount": 10000,
            "grace_days": 2,
            "remind_if_missing": True,
            "category": "系統/轉帳",
        }
    ]
    tz = ZoneInfo("Asia/Taipei")

    # Day 6 < 5 + 2 -> not overdue yet
    assert scanner.check_missing_recurring_rules(today=datetime(2026, 12, 6, 21, 0, tzinfo=tz), rules=rules) == []

    # Day 7 >= 5 + 2 -> overdue & missing -> alerts once
    m1 = scanner.check_missing_recurring_rules(today=datetime(2026, 12, 7, 21, 0, tzinfo=tz), rules=rules)
    assert len(m1) == 1 and m1[0]["rule_id"] == "r-richart"

    # Second call same month -> suppressed (already reminded)
    assert scanner.check_missing_recurring_rules(today=datetime(2026, 12, 8, 21, 0, tzinfo=tz), rules=rules) == []

    # Next month with matching income entry in ledger -> NOT missing
    scanner.ledger.upsert_rows(
        [
            {
                "page_id": "p-inc-1",
                "transaction_id": "20270105-090000-02",
                "batch_id": "20270105-090000",
                "date": "2027-01-05",
                "year_month": "2027-01",
                "item": "轉帳自 合庫",
                "currency": "TWD",
                "original_amount": 10000.0,
                "fx_rate": 1.0,
                "fee": 0.0,
                "twd_amount": 10000.0,
                "category": "系統/轉帳",
                "category_l1": "系統",
                "category_l2": "系統/轉帳",
                "project": "日常",
                "payment_method": "台新 Richart",
                "necessity": "N/A",
                "tx_type": "收入",
                "advance_status": "無",
                "counterparty": "",
                "detail": "",
                "note": "",
                "last_edited_time": "2027-01-05T09:00:00Z",
                "archived": 0,
            }
        ]
    )
    assert scanner.check_missing_recurring_rules(today=datetime(2027, 1, 8, 21, 0, tzinfo=tz), rules=rules) == []


def test_gmail_scan_run_tracking_and_unencrypted_pdf_invoice(tmp_path: Path, monkeypatch) -> None:
    import base64
    import io
    import json
    from pypdf import PdfWriter

    from app.services.gmail_scanner import extract_unencrypted_pdf_attachment_text

    # Build a minimal valid PDF in memory (unencrypted & encrypted variants)
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    unenc_buf = io.BytesIO()
    writer.write(unenc_buf)
    unenc_b64 = base64.urlsafe_b64encode(unenc_buf.getvalue()).decode("ascii")

    enc_writer = PdfWriter()
    enc_writer.add_blank_page(width=200, height=200)
    enc_writer.encrypt("secret123")
    enc_buf = io.BytesIO()
    enc_writer.write(enc_buf)
    enc_b64 = base64.urlsafe_b64encode(enc_buf.getvalue()).decode("ascii")

    # Monkeypatch PdfReader.pages text extraction for unencrypted PDF test
    class _FakePage:
        def extract_text(self):
            return "發票號碼 AB10000001 發票總金額 8,969 HITACHI 除濕機"

    class _FakePdfReader:
        def __init__(self, stream):
            raw = stream.getvalue()
            self.is_encrypted = b"/Encrypt" in raw
            self.pages = [] if self.is_encrypted else [_FakePage()]

    monkeypatch.setattr("app.services.gmail_scanner.PdfReader", _FakePdfReader)

    def fake_gws_att(args, timeout=30):
        params = json.loads(args[-1])
        if params.get("id") == "att-unenc":
            return {"data": unenc_b64}
        return {"data": enc_b64}

    monkeypatch.setattr("app.services.gmail_scanner._gws_json", fake_gws_att)

    payload_unenc = {
        "parts": [
            {
                "filename": "1.發票明細(示意圖)_AB10000001.pdf",
                "mimeType": "application/pdf",
                "body": {"attachmentId": "att-unenc", "size": 12345},
            }
        ]
    }
    pdf_txt = extract_unencrypted_pdf_attachment_text(
        "m-shopee", payload_unenc, body_text="發票日期 2026/12/14 發票號碼 AB10000001"
    )
    assert "8,969" in pdf_txt
    assert "AB10000001" in pdf_txt

    payload_enc = {
        "parts": [
            {
                "filename": "1.發票明細_enc.pdf",
                "mimeType": "application/pdf",
                "body": {"attachmentId": "att-enc", "size": 12345},
            }
        ]
    }
    assert extract_unencrypted_pdf_attachment_text("m-enc", payload_enc, body_text="發票已開立") == ""

    # End-to-end scan run history tracking (including zero-new-messages second scan)
    db_path = tmp_path / "scan_runs.db"
    scanner = GmailExpenseScanner(db_path=db_path, api_key="test-key")

    body_b64 = base64.urlsafe_b64encode(
        "悠旅生活事業股份有限公司 (星巴克) 發票日期：20261213 幣別：TWD 消費金額：140".encode("utf-8")
    ).decode("ascii")

    def fake_gws_scan(args, timeout=30):
        if "list" in args:
            return {"messages": [{"id": "m-sbux"}]}
        if "get" in args:
            return {
                "id": "m-sbux",
                "internalDate": "1797228059000",  # 2026-12-14 14:00:59 +08:00
                "payload": {
                    "headers": [
                        {"name": "From", "value": "統一資訊電子發票平台 <automail@pic.net.tw>"},
                        {"name": "Subject", "value": "【星巴克星送禮】電子發票開立通知-發票號碼：AB10000002"},
                        {"name": "Date", "value": "Mon, 14 Dec 2026 06:00:59 +0000"},
                    ],
                    "mimeType": "text/plain",
                    "body": {"data": body_b64},
                },
            }
        return {}

    monkeypatch.setattr("app.services.gmail_scanner._gws_json", fake_gws_scan)
    monkeypatch.setattr(
        scanner,
        "_extract_with_gemini",
        lambda **kwargs: {
            "is_transaction": True,
            "entries": [
                {
                    "日期": "2026-12-13",
                    "時間": None,
                    "品項": "星巴克星送禮",
                    "原幣別": "TWD",
                    "原幣金額": 140,
                    "預估台幣": 140,
                    "付款方式": "N/A",
                    "分類": "飲食/咖啡飲料",
                    "必要性": "想吃想買但合理",
                    "明細說明": "發票 AB10000002",
                }
            ],
        },
    )

    r1 = scanner.scan(days=7, sync_ledger=False, trigger_source="web")
    assert r1["status"] == "ok"
    assert r1["checked"] == 1
    assert r1["skipped_seen"] == 0
    assert len(r1["new_candidates"]) == 1
    assert r1["latest_email_at"].startswith("2026-12-14T14:00:59")
    assert "星巴克" in r1["latest_email_subject"]
    assert r1["current_run"]["trigger_source"] == "web"
    assert r1["previous_run"] is None

    # Second scan sees the same email -> skipped_seen=1, checked=0, STILL records run & previous_run
    r2 = scanner.scan(days=7, sync_ledger=False, trigger_source="telegram")
    assert r2["checked"] == 0
    assert r2["skipped_seen"] == 1
    assert r2["previous_run"]["trigger_source"] == "web"
    assert r2["latest_email_at"].startswith("2026-12-14T14:00:59")
    status = scanner.get_scan_status()
    assert len(status["recent_runs"]) == 2
    assert status["last_run"]["trigger_source"] == "telegram"


def test_dashboard_gmail_endpoints_and_quick_api_isolation(tmp_path: Path, monkeypatch) -> None:
    from app.dashboard_app import create_dashboard_app
    from app.quick_api_app import create_quick_api_app

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    db_path = tmp_path / "dash_gmail.db"
    dash = create_dashboard_app(db_path=db_path)
    client = dash.test_client()

    r_status = client.get("/api/gmail/status")
    assert r_status.status_code == 200
    data = r_status.get_json()
    assert data["status"] == "ok"
    assert "last_run" in data
    assert "statement_list" in data

    monkeypatch.setattr(
        "app.services.gmail_scanner.GmailExpenseScanner.scan",
        lambda self, **kwargs: {
            "status": "ok",
            "days": kwargs.get("days", 7),
            "total_listed": 2,
            "checked": 1,
            "skipped_seen": 1,
            "skipped_noise": 0,
            "matched_existing": 1,
            "deduped": 0,
            "new_candidates": [],
            "pending_candidates": [],
            "previous_run": None,
            "current_run": {"trigger_source": kwargs.get("trigger_source")},
            "latest_email_at": "2026-12-14T15:26:18+08:00",
            "latest_email_subject": "蝦皮電子發票",
            "scan_status": self.get_scan_status(),
        },
    )
    r_scan = client.post("/api/gmail/scan", json={"days": 7})
    assert r_scan.status_code == 200
    assert r_scan.get_json()["current_run"]["trigger_source"] == "web"

    # Security boundary: quick_api_app must NOT expose /api/gmail/*
    quick = create_quick_api_app()
    q_client = quick.test_client()
    assert q_client.get("/api/gmail/status").status_code == 404
    assert q_client.post("/api/gmail/scan").status_code == 404


def test_book_candidate_allows_reclassifying_transfer_to_expense_and_starbucks_payment(
    tmp_path: Path, monkeypatch
) -> None:
    db_path = tmp_path / "override_book.db"
    scanner = GmailExpenseScanner(db_path=db_path, api_key="test-key")

    cid_xfer = scanner._insert_candidate(
        {
            "message_id": "m-tcb-buy",
            "date": "2026-12-14",
            "time": "09:00",
            "item": "合庫轉帳 700 郵局",
            "currency": "TWD",
            "original_amount": 2750.0,
            "twd_estimate": 2750.0,
            "payment_method": "合庫",
            "category": "系統/轉帳",
            "necessity": "N/A",
            "project": "日常",
            "tx_type": "轉帳",
            "detail": "交易序號：000000000001",
            "sender": "TCB-BANK",
            "subject": "行動網路銀行轉帳對帳單通知",
            "source_kind": "email",
        }
    )
    cid_sbux = scanner._insert_candidate(
        {
            "message_id": "m-sbux-1",
            "date": "2026-12-13",
            "time": None,
            "item": "星巴克",
            "currency": "TWD",
            "original_amount": 140.0,
            "twd_estimate": 140.0,
            "payment_method": "N/A",
            "category": "家庭/飲品",
            "necessity": "想吃想買但合理",
            "project": "日常",
            "tx_type": "支出",
            "detail": "發票號碼 AB10000002",
            "sender": "automail@pic.net.tw",
            "subject": "【星巴克星送禮】電子發票開立通知",
            "source_kind": "email",
        }
    )

    sent_entries = []

    def fake_send_one(entry, user_id=None):
        sent_entries.append(entry)
        return True

    monkeypatch.setattr("app.services.gmail_scanner.send_to_webhook", fake_send_one)
    monkeypatch.setattr("app.services.gmail_scanner._best_effort_sync_local_cache", lambda entries: None)
    monkeypatch.setattr("app.services.gmail_scanner.KVStore.set", lambda self, k, v, ttl=None: True)

    # Reclassify bank transfer as an expense purchase with edited item + category
    res1 = scanner.book_candidate(
        cid_xfer,
        user_id="u1",
        item="登山外套",
        category="行程/裝備",
        necessity="想吃想買但合理",
        payment_method="合庫",
    )
    assert res1["status"] == "ok"
    assert sent_entries[-1].品項 == "登山外套"
    assert sent_entries[-1].分類 == "行程/裝備"
    assert sent_entries[-1].交易類型 == "支出"
    assert sent_entries[-1].必要性 == "想吃想買但合理"
    assert sent_entries[-1].付款方式 == "合庫"
    saved1 = scanner.get_candidate(cid_xfer)
    assert saved1["status"] == "booked"
    assert saved1["item"] == "登山外套"
    assert saved1["category"] == "行程/裝備"
    assert saved1["tx_type"] == "支出"

    # Book Starbucks using canonical payment method "星巴克"
    res2 = scanner.book_candidate(
        cid_sbux,
        user_id="u1",
        item="星巴克星送禮",
        payment_method="星巴克",
    )
    assert res2["status"] == "ok"
    assert sent_entries[-1].品項 == "星巴克星送禮"
    assert sent_entries[-1].付款方式 == "星巴克"


def test_suggest_candidate_fields_and_endpoint_isolation(tmp_path: Path, monkeypatch) -> None:
    from app.dashboard_app import create_dashboard_app
    from app.quick_api_app import create_quick_api_app

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    db_path = tmp_path / "suggest_cand.db"
    scanner = GmailExpenseScanner(db_path=db_path, api_key="test-key")

    cid = scanner._insert_candidate(
        {
            "message_id": "m-tcb-suggest",
            "date": "2026-12-14",
            "time": "09:00",
            "item": "合庫轉帳 700 郵局",
            "currency": "TWD",
            "original_amount": 2750.0,
            "twd_estimate": 2750.0,
            "payment_method": "合庫",
            "category": "系統/轉帳",
            "necessity": "N/A",
            "project": "日常",
            "tx_type": "轉帳",
            "detail": "交易序號：000000000001",
            "sender": "TCB-BANK",
            "subject": "行動網路銀行轉帳對帳單通知",
            "source_kind": "email",
        }
    )

    monkeypatch.setattr(
        "app.services.gmail_scanner.GmailExpenseScanner._call_gemini_json",
        lambda self, **kwargs: {
            "item": "登山保暖外套",
            "category": "行程/裝備",
            "necessity": "想吃想買但合理",
            "project": "登山行程",
            "tx_type": "支出",
            "payment_method": None,
            "reason": "登山裝備網購轉帳",
        },
    )

    res = scanner.suggest_candidate_fields(
        cid,
        item_text="登山保暖外套",
        current_payment="合庫",
        projects=["日常", "登山行程", "社團"],
    )
    assert res["status"] == "ok"
    s = res["suggestion"]
    assert s["item"] == "登山保暖外套"
    assert s["category"] == "行程/裝備"
    assert s["tx_type"] == "支出"
    assert s["necessity"] == "想吃想買但合理"
    assert s["project"] == "登山行程"
    assert s["payment_method"] is None

    # Test dashboard endpoint & quick_api isolation
    dash = create_dashboard_app(db_path=db_path)
    r = dash.test_client().post(f"/api/candidates/{cid}/suggest", json={"item": "登山保暖外套", "payment_method": "合庫"})
    assert r.status_code == 200
    assert r.get_json()["suggestion"]["category"] == "行程/裝備"

    q = create_quick_api_app().test_client()
    assert q.post(f"/api/candidates/{cid}/suggest", json={"item": "登山保暖外套"}).status_code == 404
