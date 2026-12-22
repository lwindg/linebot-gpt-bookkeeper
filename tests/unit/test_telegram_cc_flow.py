# -*- coding: utf-8 -*-
"""Unit tests for Telegram credit card statement reconciliation & booking flow."""

from __future__ import annotations

from typing import Any

from app.services.telegram_cc_flow import (
    CreditCardTelegramFlow,
    format_line_amount,
    is_cc_trigger_text,
    parse_cc_edit_input,
    parse_cc_pay_input,
)


class _FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []
        self.callbacks: list[dict[str, Any]] = []
        self.actions: list[str] = []

    def send_message(self, chat_id: int | str, text: str, *, reply_markup: dict | None = None) -> dict[str, Any]:
        self._assert_cb_limits(reply_markup)
        rec = {"chat_id": chat_id, "text": text, "reply_markup": reply_markup}
        self.sent.append(rec)
        return {"ok": True, "result": {"message_id": 100 + len(self.sent)}}

    def edit_message_text(
        self,
        chat_id: int | str,
        message_id: int,
        text: str,
        *,
        reply_markup: dict | None = None,
    ) -> bool:
        self._assert_cb_limits(reply_markup)
        self.edited.append(
            {"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup}
        )
        return True

    def send_chat_action(self, chat_id: int | str, action: str = "typing") -> None:
        self.actions.append(action)

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self.callbacks.append({"id": callback_id, "text": text})

    @staticmethod
    def _assert_cb_limits(reply_markup: dict | None) -> None:
        if not reply_markup:
            return
        for row in reply_markup.get("inline_keyboard") or []:
            for btn in row:
                cb = btn.get("callback_data") or ""
                assert len(cb.encode("utf-8")) <= 64, f"callback_data exceeds 64 bytes: {cb}"


class _FakeRunner:
    def __init__(self) -> None:
        self.process_calls: list[dict[str, Any]] = []
        self.link_calls: list[dict[str, Any]] = []
        self.book_calls: list[dict[str, Any]] = []
        self.ignore_calls: list[dict[str, Any]] = []
        self.reopen_calls: list[dict[str, Any]] = []
        self.pay_calls: list[dict[str, Any]] = []
        self.rerun_calls: list[dict[str, Any]] = []
        self.list_recent_calls: list[dict[str, Any]] = []
        self.mark_completed_calls: list[dict[str, Any]] = []
        self.unmark_completed_calls: list[dict[str, Any]] = []
        self.process_result: dict[str, Any] = {
            "status": "ok",
            "statement_id": "taishin-2026-12",
            "lines_total": 3,
            "matched": 1,
            "ambiguous": 1,
            "unmatched": 1,
        }
        self.recent_statements: list[dict[str, Any]] = [
            {
                "source_id": "taishin_cc",
                "bank": "台新",
                "kind": "credit_card",
                "label": "台新銀行信用卡",
                "message_id": "msg_ts_12",
                "period": "2026-12",
                "email_time": "2026-12-10T08:00:00+08:00",
                "filename": "TSB_Creditcard_202612.pdf",
                "run": None,
                "notion_existing": [],
            },
            {
                "source_id": "sinopac_cc",
                "bank": "永豐",
                "kind": "credit_card",
                "label": "永豐銀行信用卡",
                "message_id": "msg_sp_12",
                "period": "2026-12",
                "email_time": "2026-12-09T08:00:00+08:00",
                "filename": "sinopac_202612.pdf",
                "run": {"statement_id": "sinopac-2026-12", "lines_total": 5, "matched": 5, "ambiguous": 0, "unmatched": 0},
                "notion_existing": [],
            },
            {
                "source_id": "coop_bank",
                "bank": "合庫",
                "kind": "bank_statement",
                "label": "合庫綜合對帳單",
                "message_id": "msg_coop_12",
                "period": "2026-12",
                "email_time": "2026-12-08T08:00:00+08:00",
                "filename": "coop.pdf",
                "run": None,
                "notion_existing": [],
            },
        ]
        self.details_map: dict[str, dict[str, Any]] = {
            "taishin-2026-12": {
                "status": "ok",
                "statement_id": "taishin-2026-12",
                "statement_page_id": "stmt-page-uuid-001",
                "bank": "台新",
                "period": "2026-12",
                "default_target_card": "台新狗卡",
                "bill_payment": None,
                "counts": {"lines_total": 3, "matched": 1, "ambiguous": 1, "unmatched": 1, "ignored": 0},
                "billing_summary": {"total_due": 12500, "due_date": "2026-12-28"},
                "computed_totals": {"net_lines_total": 12500},
                "lines": [
                    {
                        "page_id": "11111111-1111-1111-1111-111111111111",
                        "date": "2026-12-03",
                        "description": "STARBUCKS TAIPEI",
                        "twd_amount": 165.0,
                        "currency": "TWD",
                        "foreign_amount": None,
                        "payment_method": "台新狗卡",
                        "status": "proposed",
                        "candidate_id": 41,
                        "invoice_brief": "拿鐵x1",
                        "suggested_item": "星巴克咖啡",
                        "suggested_category": "飲食/飲品",
                        "suggested_necessity": "想吃想買但合理",
                        "suggested_tx_type": "支出",
                        "suggested_ledgers": [
                            {
                                "ledger_page_ids": ["ledger-page-1"],
                                "date": "2026-12-03",
                                "item": "星巴克拿鐵",
                                "currency": "TWD",
                                "original_amount": 165.0,
                                "twd_amount": 165.0,
                                "payment_method": "台新狗卡",
                                "match_reason": "金額與日期相符",
                            }
                        ],
                    },
                    {
                        "page_id": "22222222-2222-2222-2222-222222222222",
                        "date": "2026-12-05",
                        "description": "OPENAI *CHATGPT SUBSCR",
                        "twd_amount": 650.0,
                        "currency": "USD",
                        "foreign_amount": 20.0,
                        "payment_method": "FlyGo 信用卡",
                        "status": "unmatched",
                        "candidate_id": 42,
                        "invoice_brief": "",
                        "suggested_item": "ChatGPT 訂閱",
                        "suggested_category": "個人/訂閱服務",
                        "suggested_necessity": "必要日常支出",
                        "suggested_tx_type": "支出",
                        "suggested_ledgers": [],
                    },
                    {
                        "page_id": "33333333-3333-3333-3333-333333333333",
                        "date": "2026-12-01",
                        "description": "FAMILY MART",
                        "twd_amount": 120.0,
                        "currency": "TWD",
                        "foreign_amount": None,
                        "payment_method": "台新狗卡",
                        "status": "matched",
                        "candidate_id": None,
                        "suggested_ledgers": [],
                    },
                ],
            }
        }

    def list_recent_statements(self, *, days: int = 50, source_id: str | None = None) -> list[dict[str, Any]]:
        self.list_recent_calls.append({"days": days, "source_id": source_id})
        return list(self.recent_statements)

    def mark_statement_completed(self, **kwargs) -> dict[str, Any]:
        self.mark_completed_calls.append(kwargs)
        return {
            "status": "ok",
            "run": {
                "message_id": kwargs.get("message_id", ""),
                "source_id": kwargs.get("source_id", ""),
                "bank": kwargs.get("bank", ""),
                "period": kwargs.get("period", ""),
                "statement_id": kwargs.get("statement_id", ""),
                "status": "completed",
            },
            "message": f"✅ 已將「{kwargs.get('bank', '')} {kwargs.get('period', '')}」標記為已完成",
        }

    def unmark_statement_completed(self, **kwargs) -> dict[str, Any]:
        self.unmark_completed_calls.append(kwargs)
        sid = kwargs.get("statement_id", "")
        return {
            "status": "ok",
            "run": {"statement_id": sid, "status": "ok"} if sid else None,
            "message": "↩️ 已取消已完成標記",
        }

    def list_credit_card_history(self, *, period: str | None = None, bank: str | None = None) -> dict[str, Any]:
        return {
            "status": "ok",
            "statements": [
                {
                    "statement_id": "taishin-2026-12",
                    "bank": "台新",
                    "period": "2026-12",
                    "title": "台新 2026-12",
                    "counts": {"lines_total": 3, "matched": 1, "ambiguous": 1, "unmatched": 1},
                }
            ],
            "total": 1,
        }

    def process_statement(self, **kwargs) -> dict[str, Any]:
        self.process_calls.append(kwargs)
        return dict(self.process_result)

    def get_statement_details(self, *, statement_id: str, **kwargs) -> dict[str, Any]:
        import copy

        return copy.deepcopy(self.details_map[statement_id])

    def rerun_reconcile(self, *, statement_id: str, **kwargs) -> dict[str, Any]:
        self.rerun_calls.append({"statement_id": statement_id, **kwargs})
        d = self.get_statement_details(statement_id=statement_id)
        d["message"] = "🔁 重新配對完成！已匹配 2｜需確認 0｜未匹配 1｜忽略 0"
        return d

    def link_statement_line(self, **kwargs) -> dict[str, Any]:
        self.link_calls.append(kwargs)
        return {"status": "ok", "message": "🔗 已綁定 1 筆帳目並標為已匹配"}

    def book_statement_line(self, **kwargs) -> dict[str, Any]:
        self.book_calls.append(kwargs)
        tx_id = f"20261222-0000{len(self.book_calls):02d}"
        return {
            "status": "ok",
            "transaction_ids": [tx_id],
            "message": f"✅ 已轉記帳並匹配｜{kwargs['item']}",
        }

    def ignore_statement_line(self, **kwargs) -> dict[str, Any]:
        self.ignore_calls.append(kwargs)
        return {"status": "ok", "message": "🗑️ 已標記為忽略"}

    def reopen_statement_line(self, **kwargs) -> dict[str, Any]:
        self.reopen_calls.append(kwargs)
        return {"status": "ok", "message": "↩️ 已恢復為未匹配"}

    def book_statement_payment(self, **kwargs) -> dict[str, Any]:
        self.pay_calls.append(kwargs)
        return {
            "status": "ok",
            "bill_payment": {
                "date": kwargs.get("date_str") or "2026-12-22",
                "amount": kwargs["amount"],
                "payer_account": kwargs["payer_account"],
                "target_card": kwargs.get("target_card") or "台新狗卡",
            },
            "message": f"✅ 已記繳卡費（雙分錄）｜{kwargs['payer_account']} → 台新狗卡 NT${round(kwargs['amount']):,}",
        }


class _FakeScanner:
    def suggest_fields_for_context(self, **kwargs) -> dict[str, Any]:
        return {
            "status": "ok",
            "suggestion": {
                "item": kwargs["item_text"],
                "category": "個人/訂閱服務",
                "necessity": "必要日常支出",
                "project": "日常",
                "tx_type": "支出",
                "payment_method": None,
                "reason": "AI 訂閱服務",
            },
        }


def _all_buttons(markup: dict | None) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for row in (markup or {}).get("inline_keyboard") or []:
        out.extend(row)
    return out


def test_helper_parsers_and_triggers():
    assert is_cc_trigger_text("信用卡對帳")
    assert is_cc_trigger_text(" 信用卡 帳單 ")
    assert not is_cc_trigger_text("剛剛用台新刷了500")

    assert format_line_amount({"twd_amount": 650, "currency": "USD", "foreign_amount": 20}) == "USD 20（NT$650）"
    assert format_line_amount({"twd_amount": 165, "currency": "TWD", "foreign_amount": None}) == "NT$165"

    parsed = parse_cc_edit_input("Costco烤雞 分類:飲食/食材 專案:日常 備註:聚餐")
    assert parsed["item_text"] == "Costco烤雞"
    assert parsed["category"] == "飲食/食材"
    assert parsed["project"] == "日常"
    assert parsed["detail"] == "聚餐"

    pay1 = parse_cc_pay_input("15,800", today="2026-12-22")
    assert pay1 == {"status": "ok", "amount": 15800.0, "date": "2026-12-22", "payer_account": "合庫"}

    pay2 = parse_cc_pay_input("12500 2026-12-20 台新 Richart", today="2026-12-22")
    assert pay2 == {"status": "ok", "amount": 12500.0, "date": "2026-12-20", "payer_account": "台新 Richart"}


def test_cc_recent_menu_and_new_statement_reconcile_flow():
    bot = _FakeBot()
    runner = _FakeRunner()
    flow = CreditCardTelegramFlow(bot, runner_factory=lambda: runner, scanner_factory=_FakeScanner)

    flow.handle_command(chat_id=99, user_id="u1", text="/cc")
    assert len(bot.sent) == 1
    assert "⏳" in bot.sent[0]["text"]
    msg = bot.edited[-1]
    btns = _all_buttons(msg["reply_markup"])
    labels = [b["text"] for b in btns]
    # Only credit_card sources shown; bank_statement (合庫) excluded
    assert any("🆕 台新 2026-12" in l for l in labels)
    assert any("✅ 永豐 2026-12" in l for l in labels)
    assert not any("合庫" in l for l in labels)

    taishin_btn = next(b for b in btns if "台新 2026-12" in b["text"])
    flow.handle_callback(cb_id="cb1", chat_id=99, user_id="u1", message_id=101, data=taishin_btn["callback_data"])

    # Tapping an unprocessed statement first offers action options (Run PDF reconcile vs Mark Completed)
    assert len(runner.process_calls) == 0
    opt_view = bot.edited[-1]
    opt_btns = _all_buttons(opt_view["reply_markup"])
    assert any("標記為已完成" in b["text"] for b in opt_btns)
    run_btn = next(b for b in opt_btns if "解密 PDF 並執行對帳" in b["text"])

    flow.handle_callback(cb_id="cb1b", chat_id=99, user_id="u1", message_id=101, data=run_btn["callback_data"])

    assert len(runner.process_calls) == 1
    assert runner.process_calls[0]["source_id"] == "taishin_cc"
    assert runner.process_calls[0]["notify_telegram"] is False
    assert runner.process_calls[0]["force"] is False

    # Last edit should be the statement overview
    overview = bot.edited[-1]
    assert "台新 2026-12 帳單對帳總覽" in overview["text"]
    assert "NT$12,500" in overview["text"]
    ov_btns = _all_buttons(overview["reply_markup"])
    assert any("逐筆對帳／補記（2 筆）" in b["text"] for b in ov_btns)


def test_cc_already_exists_offers_view_and_force():
    bot = _FakeBot()
    runner = _FakeRunner()
    runner.process_result = {
        "status": "already_exists",
        "existing_statements": [{"statement_id": "taishin-2026-12"}],
        "message": "⚠️ Notion 已有「台新 2026-12」帳單紀錄",
    }
    flow = CreditCardTelegramFlow(bot, runner_factory=lambda: runner, scanner_factory=_FakeScanner)
    flow.handle_command(chat_id=99, user_id="u1", text="/cc")
    taishin_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "台新 2026-12" in b["text"])

    flow.handle_callback(cb_id="cb1", chat_id=99, user_id="u1", message_id=101, data=taishin_btn["callback_data"])
    run_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "解密 PDF 並執行對帳" in b["text"])
    flow.handle_callback(cb_id="cb2", chat_id=99, user_id="u1", message_id=101, data=run_btn["callback_data"])
    last_edit = bot.edited[-1]
    btns = _all_buttons(last_edit["reply_markup"])
    assert any("檢視既有帳單明細" in b["text"] for b in btns)
    assert any("強制重新匯入對帳" in b["text"] for b in btns)


def test_cc_recent_menu_uses_cache_on_back_and_refreshes_on_explicit_rescan():
    bot = _FakeBot()
    runner = _FakeRunner()
    flow = CreditCardTelegramFlow(bot, runner_factory=lambda: runner, scanner_factory=_FakeScanner)

    # First /cc scans Gmail once
    flow.handle_command(chat_id=99, user_id="u1", text="/cc")
    assert len(runner.list_recent_calls) == 1
    taishin_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "台新 2026-12" in b["text"])

    # Tap into unprocessed statement -> click Back to recent menu
    flow.handle_callback(cb_id="c1", chat_id=99, user_id="u1", message_id=101, data=taishin_btn["callback_data"])
    back_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "回近期帳單" in b["text"])
    flow.handle_callback(cb_id="c2", chat_id=99, user_id="u1", message_id=101, data=back_btn["callback_data"])

    # Still only 1 Gmail scan! Returned instantaneously from cache
    assert len(runner.list_recent_calls) == 1
    assert "快取" in bot.edited[-1]["text"]

    # Clicking explicit rescan button forces a fresh Gmail scan
    rescan_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "重新掃描 Gmail" in b["text"])
    flow.handle_callback(cb_id="c3", chat_id=99, user_id="u1", message_id=101, data=rescan_btn["callback_data"])
    assert len(runner.list_recent_calls) == 2


def test_cc_mark_and_unmark_completed_on_unprocessed_and_overview_statements():
    bot = _FakeBot()
    runner = _FakeRunner()
    flow = CreditCardTelegramFlow(bot, runner_factory=lambda: runner, scanner_factory=_FakeScanner)

    # 1) Unprocessed Gmail statement -> mark completed -> return to cached menu shows ✅ (已完成)
    flow.handle_command(chat_id=99, user_id="u1", text="/cc")
    taishin_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "台新 2026-12" in b["text"])
    flow.handle_callback(cb_id="m1", chat_id=99, user_id="u1", message_id=101, data=taishin_btn["callback_data"])
    done_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "標記為已完成" in b["text"])
    flow.handle_callback(cb_id="m2", chat_id=99, user_id="u1", message_id=101, data=done_btn["callback_data"])
    assert len(runner.mark_completed_calls) == 1
    assert "已標記為已完成" in bot.edited[-1]["text"]

    # Return to recent menu without rescanning Gmail -> badge updated to ✅ 台新 2026-12（已完成）
    back_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "回近期帳單" in b["text"])
    flow.handle_callback(cb_id="m3", chat_id=99, user_id="u1", message_id=101, data=back_btn["callback_data"])
    assert len(runner.list_recent_calls) == 1
    menu_btns = _all_buttons(bot.edited[-1]["reply_markup"])
    completed_btn = next(b for b in menu_btns if "台新 2026-12" in b["text"])
    assert "✅ 台新 2026-12（已完成）" in completed_btn["text"]

    # Tap back in -> unmark completed -> badge returns to 🆕
    flow.handle_callback(cb_id="m4", chat_id=99, user_id="u1", message_id=101, data=completed_btn["callback_data"])
    undone_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "取消已完成標記" in b["text"])
    flow.handle_callback(cb_id="m5", chat_id=99, user_id="u1", message_id=101, data=undone_btn["callback_data"])
    assert len(runner.unmark_completed_calls) == 1
    back_btn2 = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "回近期帳單" in b["text"])
    flow.handle_callback(cb_id="m6", chat_id=99, user_id="u1", message_id=101, data=back_btn2["callback_data"])
    assert any("🆕 台新 2026-12" in b["text"] for b in _all_buttons(bot.edited[-1]["reply_markup"]))

    # 2) Imported statement overview with actionable lines -> mark completed -> unmark
    flow.show_statement_overview(chat_id=99, statement_id="taishin-2026-12")
    sdone_btn = next(b for b in _all_buttons(bot.sent[-1]["reply_markup"]) if "標記此帳單已完成" in b["text"])
    flow.handle_callback(cb_id="s1", chat_id=99, user_id="u1", message_id=110, data=sdone_btn["callback_data"])
    assert "已手動標記為已完成" in bot.edited[-1]["text"]
    assert any("取消已完成標記" in b["text"] for b in _all_buttons(bot.edited[-1]["reply_markup"]))


def test_cc_zero_due_statement_shows_exempt_payment_line():
    bot = _FakeBot()
    runner = _FakeRunner()
    runner.details_map["dbs-2026-11"] = {
        "status": "ok",
        "statement_id": "dbs-2026-11",
        "statement_page_id": "stmt-dbs-11",
        "bank": "星展",
        "period": "2026-11",
        "default_target_card": "星展永續卡",
        "bill_payment": None,
        "counts": {"lines_total": 1, "matched": 0, "ambiguous": 0, "unmatched": 0, "ignored": 1},
        "billing_summary": {"total_due": 0.0, "previous_balance": 400.0, "payment_received": 400.0},
        "computed_totals": {"charges_total": 0.0, "credits_total": 0.0, "net_lines_total": 0.0, "payment_ack_total": -400.0},
        "lines": [
            {
                "page_id": "dbs-line-1",
                "date": "2026-10-30",
                "description": "ATM/網路繳款/本行帳戶繳款",
                "twd_amount": -400.0,
                "currency": "TWD",
                "foreign_amount": None,
                "payment_method": "星展永續卡",
                "status": "ignored",
            }
        ],
    }
    flow = CreditCardTelegramFlow(bot, runner_factory=lambda: runner, scanner_factory=_FakeScanner)
    flow.show_statement_overview(chat_id=99, statement_id="dbs-2026-11")
    text = bot.sent[-1]["text"]
    assert "本期免繳（應繳 NT$0）" in text
    assert "所有消費明細都已處理完成" in text


def test_cc_line_review_link_edit_book_ignore_and_pay_bill():
    bot = _FakeBot()
    runner = _FakeRunner()
    flow = CreditCardTelegramFlow(bot, runner_factory=lambda: runner, scanner_factory=_FakeScanner)

    # Open history -> open taishin-2026-12 overview
    flow.handle_command(chat_id=99, user_id="u1", text="/cc 歷史")
    hist_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "台新 2026-12" in b["text"])
    flow.handle_callback(cb_id="cb1", chat_id=99, user_id="u1", message_id=101, data=hist_btn["callback_data"])

    ov_btns = _all_buttons(bot.edited[-1]["reply_markup"])
    review_btn = next(b for b in ov_btns if "逐筆對帳／補記" in b["text"])
    flow.handle_callback(cb_id="cb2", chat_id=99, user_id="u1", message_id=101, data=review_btn["callback_data"])

    # Card 1/2: STARBUCKS with suggested ledger -> click Link
    card1 = bot.edited[-1]
    assert "STARBUCKS TAIPEI" in card1["text"]
    assert "拿鐵x1" in card1["text"]
    link_btn = next(b for b in _all_buttons(card1["reply_markup"]) if b["text"].startswith("🔗 綁定 #1"))
    flow.handle_callback(cb_id="cb3", chat_id=99, user_id="u1", message_id=101, data=link_btn["callback_data"])

    assert len(runner.link_calls) == 1
    assert runner.link_calls[0]["ledger_page_ids"] == ["ledger-page-1"]
    assert runner.link_calls[0]["candidate_id"] == 41

    # Auto-advanced to Card 1/1: OPENAI -> click Edit Item/Category
    card2 = bot.edited[-1]
    assert "OPENAI *CHATGPT SUBSCR" in card2["text"]
    assert "USD 20（NT$650）" in card2["text"]
    edit_btn = next(b for b in _all_buttons(card2["reply_markup"]) if "改品項/分類入帳" in b["text"])
    flow.handle_callback(cb_id="cb4", chat_id=99, user_id="u1", message_id=101, data=edit_btn["callback_data"])
    assert flow.has_active_edit("u1")

    # User replies with edited text + project override
    handled = flow.handle_text_input(chat_id=99, user_id="u1", text="ChatGPT Plus 專案:AI工具")
    assert handled is True
    assert not flow.has_active_edit("u1")

    preview = bot.edited[-1]
    assert "ChatGPT Plus" in preview["text"]
    assert "個人/訂閱服務" in preview["text"]
    assert "AI工具" in preview["text"]

    confirm_btn = next(b for b in _all_buttons(preview["reply_markup"]) if "確認入帳並匹配" in b["text"])
    flow.handle_callback(cb_id="cb5", chat_id=99, user_id="u1", message_id=105, data=confirm_btn["callback_data"])

    assert len(runner.book_calls) == 1
    assert runner.book_calls[0]["item"] == "ChatGPT Plus"
    assert runner.book_calls[0]["category"] == "個人/訂閱服務"
    assert runner.book_calls[0]["project"] == "AI工具"
    assert runner.book_calls[0]["payment_method"] == "FlyGo 信用卡"

    # All lines done -> completion message has pay-bill button
    done_msg = bot.sent[-1]
    assert "已處理完畢" in done_msg["text"]
    pay_btn = next(b for b in _all_buttons(done_msg["reply_markup"]) if "記繳卡費" in b["text"])
    flow.handle_callback(cb_id="cb6", chat_id=99, user_id="u1", message_id=106, data=pay_btn["callback_data"])

    pay_menu = bot.edited[-1]
    assert "NT$12,500" in pay_menu["text"]
    coop_pay_btn = next(b for b in _all_buttons(pay_menu["reply_markup"]) if "用 合庫 繳" in b["text"])
    flow.handle_callback(cb_id="cb7", chat_id=99, user_id="u1", message_id=106, data=coop_pay_btn["callback_data"])

    assert len(runner.pay_calls) == 1
    assert runner.pay_calls[0]["amount"] == 12500.0
    assert runner.pay_calls[0]["payer_account"] == "合庫"
    assert runner.pay_calls[0]["target_card"] == "台新狗卡"


def test_cc_direct_book_ignore_reopen_and_custom_pay():
    bot = _FakeBot()
    runner = _FakeRunner()
    flow = CreditCardTelegramFlow(bot, runner_factory=lambda: runner, scanner_factory=_FakeScanner)

    flow.show_statement_overview(chat_id=99, statement_id="taishin-2026-12")
    ov_btns = _all_buttons(bot.sent[-1]["reply_markup"])
    review_btn = next(b for b in ov_btns if "逐筆對帳／補記" in b["text"])
    flow.handle_callback(cb_id="c1", chat_id=99, user_id="u1", message_id=101, data=review_btn["callback_data"])

    # Direct book line 1
    bk_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "直接轉記帳" in b["text"])
    flow.handle_callback(cb_id="c2", chat_id=99, user_id="u1", message_id=101, data=bk_btn["callback_data"])
    assert len(runner.book_calls) == 1
    assert runner.book_calls[0]["item"] == "星巴克咖啡"
    assert any("撤銷這筆" in b["text"] for b in _all_buttons(bot.sent[-1]["reply_markup"]))

    # Ignore line 2
    ig_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "忽略此筆" in b["text"])
    flow.handle_callback(cb_id="c3", chat_id=99, user_id="u1", message_id=101, data=ig_btn["callback_data"])
    assert len(runner.ignore_calls) == 1

    # Reopen via ignored list
    flow.show_ignored_lines(chat_id=99, statement_id="taishin-2026-12")
    ro_btn = next(b for b in _all_buttons(bot.sent[-1]["reply_markup"]) if "恢復 #1" in b["text"])
    flow.handle_callback(cb_id="c4", chat_id=99, user_id="u1", message_id=105, data=ro_btn["callback_data"])
    assert len(runner.reopen_calls) == 1

    # Custom bill payment
    flow.show_pay_bill_menu(chat_id=99, statement_id="taishin-2026-12")
    payc_btn = next(b for b in _all_buttons(bot.sent[-1]["reply_markup"]) if "自訂金額" in b["text"])
    flow.handle_callback(cb_id="c5", chat_id=99, user_id="u1", message_id=106, data=payc_btn["callback_data"])
    assert flow.has_active_edit("u1")

    assert flow.handle_text_input(chat_id=99, user_id="u1", text="13200 2026-12-21 台新 Richart")
    confirm_pay = next(b for b in _all_buttons(bot.sent[-1]["reply_markup"]) if "確認寫入繳卡費" in b["text"])
    flow.handle_callback(cb_id="c6", chat_id=99, user_id="u1", message_id=108, data=confirm_pay["callback_data"])
    assert len(runner.pay_calls) == 1
    assert runner.pay_calls[0]["amount"] == 13200.0
    assert runner.pay_calls[0]["date_str"] == "2026-12-21"
    assert runner.pay_calls[0]["payer_account"] == "台新 Richart"


def test_telegram_bot_routes_cc_command_trigger_and_callbacks(monkeypatch):
    from app.telegram_bot import TelegramBookkeeperBot

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    bot = TelegramBookkeeperBot(token="dummy-token", allowed_users={"1000000001"})
    runner = _FakeRunner()
    sent: list[dict[str, Any]] = []
    edited: list[dict[str, Any]] = []
    answers: list[str] = []

    monkeypatch.setattr(bot, "send_chat_action", lambda *a, **kw: None)
    monkeypatch.setattr(
        bot,
        "send_message",
        lambda chat_id, text, reply_markup=None: sent.append({"text": text, "reply_markup": reply_markup})
        or {"ok": True, "result": {"message_id": 200 + len(sent)}},
    )
    monkeypatch.setattr(
        bot,
        "edit_message_text",
        lambda chat_id, message_id, text, reply_markup=None: edited.append({"text": text, "reply_markup": reply_markup}) or True,
    )
    monkeypatch.setattr(bot, "answer_callback", lambda cb_id, text="": answers.append(text))
    bot.cc_flow._runner_factory = lambda: runner
    bot.cc_flow._scanner_factory = _FakeScanner

    # /cc command
    bot.handle_message({"from": {"id": 1000000001}, "chat": {"id": 1000000001}, "text": "/cc"})
    assert "⏳" in sent[0]["text"]
    assert "近期信用卡帳單" in edited[-1]["text"]
    first_menu_markup = edited[-1]["reply_markup"]

    # Natural-language trigger
    bot.handle_message({"from": {"id": 1000000001}, "chat": {"id": 1000000001}, "text": "信用卡對帳"})
    assert "近期信用卡帳單" in edited[-1]["text"]

    # Callback routing
    hist_btn = next(b for b in _all_buttons(first_menu_markup) if "歷史" in b["text"])
    bot.handle_callback(
        {
            "id": "cb_hist",
            "from": {"id": 1000000001},
            "message": {"chat": {"id": 1000000001}, "message_id": 55},
            "data": hist_btn["callback_data"],
        }
    )
    assert "歷史信用卡帳單" in edited[-1]["text"]

    # Active edit cleared by /cancel
    bot.cc_flow._edit_state["1000000001"] = {"mode": "edit_line", "created_at": 9999999999.0}
    assert bot.cc_flow.has_active_edit("1000000001")
    bot.handle_message({"from": {"id": 1000000001}, "chat": {"id": 1000000001}, "text": "/cancel"})
    assert not bot.cc_flow.has_active_edit("1000000001")
    assert "已取消編輯" in sent[-1]["text"]


def test_edit_line_invalid_category_keeps_edit_mode_and_warns():
    bot = _FakeBot()
    runner = _FakeRunner()
    flow = CreditCardTelegramFlow(bot, runner_factory=lambda: runner, scanner_factory=_FakeScanner)

    flow.show_statement_overview(chat_id=99, statement_id="taishin-2026-12")
    ov_btns = _all_buttons(bot.sent[-1]["reply_markup"])
    review_btn = next(b for b in ov_btns if "逐筆對帳／補記" in b["text"])
    flow.handle_callback(cb_id="c1", chat_id=99, user_id="u1", message_id=101, data=review_btn["callback_data"])

    edit_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "改品項/分類入帳" in b["text"])
    flow.handle_callback(cb_id="c2", chat_id=99, user_id="u1", message_id=101, data=edit_btn["callback_data"])
    assert flow.has_active_edit("u1")

    # Invalid manual category should warn clearly and keep edit mode active for retry
    assert flow.handle_text_input(chat_id=99, user_id="u1", text="星巴克 分類:不存在的奇怪分類")
    assert flow.has_active_edit("u1")
    assert "不在 Notion 清單中" in bot.sent[-1]["text"]

    # Partial substring like `費` offers clickable category suggestion buttons
    assert flow.handle_text_input(chat_id=99, user_id="u1", text="電話費 分類:費")
    assert flow.has_active_edit("u1")
    pick_btns = _all_buttons(bot.sent[-1]["reply_markup"])
    fee_btn = next(b for b in pick_btns if "費" in b["text"])
    flow.handle_callback(cb_id="c_pcat", chat_id=99, user_id="u1", message_id=108, data=fee_btn["callback_data"])
    assert not flow.has_active_edit("u1")
    assert "確認補記內容" in bot.sent[-1]["text"]


def test_edit_cashback_to_expense_rebate_fixes_na_necessity():
    bot = _FakeBot()
    runner = _FakeRunner()
    runner.details_map["taishin-2026-12"]["lines"][0].update(
        {
            "description": "刷卡現金回饋－聯邦綠卡生活代扣繳回饋",
            "twd_amount": -23.0,
            "suggested_item": "刷卡現金回饋－聯邦綠卡生活代扣繳回饋",
            "suggested_category": "收入/回饋金",
            "suggested_necessity": "N/A",
            "suggested_tx_type": "收入",
        }
    )
    flow = CreditCardTelegramFlow(bot, runner_factory=lambda: runner, scanner_factory=_FakeScanner)
    flow.show_statement_overview(chat_id=99, statement_id="taishin-2026-12")
    review_btn = next(b for b in _all_buttons(bot.sent[-1]["reply_markup"]) if "逐筆對帳／補記" in b["text"])
    flow.handle_callback(cb_id="c1", chat_id=99, user_id="u1", message_id=101, data=review_btn["callback_data"])
    edit_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "改品項/分類入帳" in b["text"])
    flow.handle_callback(cb_id="c2", chat_id=99, user_id="u1", message_id=101, data=edit_btn["callback_data"])

    assert flow.handle_text_input(chat_id=99, user_id="u1", text="分類:折抵/回饋")
    preview = bot.sent[-1]
    assert "分類：折抵/回饋｜必要性：必要日常支出" in preview["text"]
    confirm_btn = next(b for b in _all_buttons(preview["reply_markup"]) if "確認入帳並匹配" in b["text"])
    flow.handle_callback(cb_id="c3", chat_id=99, user_id="u1", message_id=105, data=confirm_btn["callback_data"])
    assert len(runner.book_calls) == 1
    assert runner.book_calls[0]["category"] == "折抵/回饋"
    assert runner.book_calls[0]["necessity"] == "必要日常支出"


def test_cashback_line_suggests_valid_income_rebate_category(tmp_path, monkeypatch):
    from app.services import statement_pdf_runner as spr

    db = tmp_path / "ledger.db"
    runner = spr.StatementPdfRunner(db_path=db, api_key="test-key")
    monkeypatch.setattr(
        spr,
        "_fetch_statement_lines",
        lambda sid: [
            {
                "id": "line-cashback-1",
                "properties": {
                    "Name": {"title": [{"plain_text": "聯邦綠卡現金回饋"}]},
                    "消費明細": {"rich_text": [{"plain_text": "聯邦綠卡現金回饋"}]},
                    "消費日": {"date": {"start": "2026-12-10"}},
                    "新臺幣金額": {"number": -120},
                    "幣別": {"select": {"name": "TWD"}},
                    "付款方式": {"select": {"name": "聯邦綠卡"}},
                    "對帳狀態": {"select": {"name": "unmatched"}},
                    "對應帳目": {"relation": []},
                    "所屬帳單": {"relation": [{"id": "stmt-page-1"}]},
                },
            }
        ],
    )
    monkeypatch.setattr(runner.ledger, "sync_date_range_from_notion", lambda **kw: None)

    details = runner.get_statement_details(statement_id="union-2026-12")
    ln = details["lines"][0]
    assert ln["suggested_tx_type"] == "收入"
    assert ln["suggested_category"] == "收入/回饋金"
    assert ln["suggested_necessity"] == "N/A"


def test_batch_review_toggle_single_cancel_and_batch_book(monkeypatch):
    bot = _FakeBot()
    runner = _FakeRunner()
    saved_kv: dict[str, Any] = {}

    class _FakeKV:
        def set(self, k: str, v: Any, ttl: int = 0) -> bool:
            saved_kv[k] = v
            return True

    monkeypatch.setattr("app.services.telegram_cc_flow.KVStore", _FakeKV)

    flow = CreditCardTelegramFlow(bot, runner_factory=lambda: runner, scanner_factory=_FakeScanner)
    flow.show_statement_overview(chat_id=99, statement_id="taishin-2026-12")
    ov_btns = _all_buttons(bot.sent[-1]["reply_markup"])
    batch_btn = next(b for b in ov_btns if "檢視全部＆整批轉記帳（2 筆）" in b["text"])

    # Open batch review
    flow.handle_callback(cb_id="b1", chat_id=99, user_id="u1", message_id=101, data=batch_btn["callback_data"])
    view1 = bot.edited[-1]
    assert "已勾選：2/2 筆" in view1["text"]
    assert "⚠️疑似已有帳目" in view1["text"]
    assert "星巴克咖啡" in view1["text"]
    assert "ChatGPT 訂閱" in view1["text"]

    # Toggle #1 OFF (single cancel)
    toggle1 = next(b for b in _all_buttons(view1["reply_markup"]) if b["text"].startswith("✅ #1"))
    flow.handle_callback(cb_id="b2", chat_id=99, user_id="u1", message_id=101, data=toggle1["callback_data"])
    view2 = bot.edited[-1]
    assert "已勾選：1/2 筆" in view2["text"]
    assert "（已取消）" in view2["text"]
    assert any("⬜ #1" in b["text"] for b in _all_buttons(view2["reply_markup"]))
    confirm_btn = next(b for b in _all_buttons(view2["reply_markup"]) if "確認全數轉記帳（1 筆）" in b["text"])

    # Execute batch book -> only #2 (ChatGPT) should be booked; #1 remains unmatched
    flow.handle_callback(cb_id="b3", chat_id=99, user_id="u1", message_id=101, data=confirm_btn["callback_data"])
    assert len(runner.book_calls) == 1
    assert runner.book_calls[0]["item"] == "ChatGPT 訂閱"
    done_view = bot.edited[-1]
    assert "整批轉記帳完成" in done_view["text"]
    assert "成功入帳並匹配：1/1 筆" in done_view["text"]
    assert "剩餘未處理（含先前取消勾選）：1 筆" in done_view["text"]
    assert any("撤銷這批（1 筆）" in b["text"] for b in _all_buttons(done_view["reply_markup"]))
    assert saved_kv.get("assistant_last_created:u1") == {"transaction_ids": ["20261222-000001"]}


def test_batch_select_none_and_all_then_book_all(monkeypatch):
    bot = _FakeBot()
    runner = _FakeRunner()
    saved_kv: dict[str, Any] = {}

    class _FakeKV:
        def set(self, k: str, v: Any, ttl: int = 0) -> bool:
            saved_kv[k] = v
            return True

    monkeypatch.setattr("app.services.telegram_cc_flow.KVStore", _FakeKV)

    flow = CreditCardTelegramFlow(bot, runner_factory=lambda: runner, scanner_factory=_FakeScanner)
    flow.show_statement_overview(chat_id=99, statement_id="taishin-2026-12")
    batch_btn = next(b for b in _all_buttons(bot.sent[-1]["reply_markup"]) if "檢視全部＆整批轉記帳" in b["text"])
    flow.handle_callback(cb_id="b1", chat_id=99, user_id="u1", message_id=101, data=batch_btn["callback_data"])

    # Click 全取消 -> confirm button hidden
    none_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "全取消" in b["text"])
    flow.handle_callback(cb_id="b2", chat_id=99, user_id="u1", message_id=101, data=none_btn["callback_data"])
    assert "已勾選：0/2 筆" in bot.edited[-1]["text"]
    assert not any("確認全數轉記帳" in b["text"] for b in _all_buttons(bot.edited[-1]["reply_markup"]))

    # Click 全選 -> confirm button shows 2 items
    all_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "全選" in b["text"])
    flow.handle_callback(cb_id="b3", chat_id=99, user_id="u1", message_id=101, data=all_btn["callback_data"])
    confirm_btn = next(b for b in _all_buttons(bot.edited[-1]["reply_markup"]) if "確認全數轉記帳（2 筆）" in b["text"])

    flow.handle_callback(cb_id="b4", chat_id=99, user_id="u1", message_id=101, data=confirm_btn["callback_data"])
    assert len(runner.book_calls) == 2
    assert saved_kv.get("assistant_last_created:u1") == {
        "transaction_ids": ["20261222-000001", "20261222-000002"]
    }
    assert any("一鍵記繳卡費" in b["text"] for b in _all_buttons(bot.edited[-1]["reply_markup"]))

