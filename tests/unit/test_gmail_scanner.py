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
