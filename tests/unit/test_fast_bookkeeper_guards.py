# -*- coding: utf-8 -*-
"""Regression tests: phantom bookings from silent audio, and stored-value top-ups."""

import pytest

from app.services import audio_guard
from app.services.fast_bookkeeper import FastBookkeeper

USER = "u-test"


class DummyLock:
    def __init__(self, user_id):
        self.user_id = user_id

    def get_payment_lock(self):
        return "台新狗卡"

    def get_project_lock(self):
        return None

    def get_currency_lock(self):
        return "JPY"

    def get_reconcile_lock(self):
        return None


@pytest.fixture
def bk(monkeypatch):
    monkeypatch.setattr("app.services.fast_bookkeeper.LockService", DummyLock)
    monkeypatch.setattr("app.assistant_cli.LockService", DummyLock)
    monkeypatch.setattr("app.converter.LockService", DummyLock)
    monkeypatch.setattr("app.services.fast_bookkeeper.get_project_options", lambda kv: (["日常"], None))
    monkeypatch.setattr("app.services.exchange_rate.ExchangeRateService.get_rate", lambda self, cur: 0.21)
    monkeypatch.setattr(audio_guard, "measure_peak_db", lambda *a, **kw: -10.0)

    def no_write(*a, **kw):
        raise AssertionError("must not write")

    monkeypatch.setattr("app.services.fast_bookkeeper.send_to_webhook", no_write)
    monkeypatch.setattr("app.services.fast_bookkeeper.send_multiple_webhooks", no_write)
    return FastBookkeeper(api_key="test-key", model="m")


def _booking(transcript):
    return {
        "intent": "bookkeeping",
        "transcript": transcript,
        "entries": [
            {"品項": "麥當勞", "原幣金額": 180, "原幣別": "TWD", "付款方式": "台新狗卡", "分類": "個人/餐飲", "必要性": "想吃想買但合理"}
        ],
    }


def _stub_audio(monkeypatch, bk, main, heard):
    """Answer the bookkeeping call with `main` and the neutral transcription with `heard`."""

    def fake(*, system_prompt, user_parts):
        if system_prompt == audio_guard.TRANSCRIBE_PROMPT:
            if isinstance(heard, Exception):
                raise heard
            return heard, "m"
        return main, "m"

    monkeypatch.setattr(bk, "_call_gemini", fake)


def test_silent_clip_is_dropped_without_calling_gemini(monkeypatch, bk) -> None:
    monkeypatch.setattr(audio_guard, "measure_peak_db", lambda *a, **kw: -91.0)
    monkeypatch.setattr(bk, "_call_gemini", lambda **kw: pytest.fail("Gemini must not be called"))
    res = bk.handle_audio(b"x", user_id=USER)
    assert (res.status, res.data["reason"]) == ("cancelled", "noise_or_empty")


@pytest.mark.parametrize("heard", [{"has_speech": False, "transcript": ""}, {"has_speech": True, "transcript": ""}])
def test_invented_transcript_without_speech_is_not_booked(monkeypatch, bk, heard) -> None:
    _stub_audio(monkeypatch, bk, _booking("麥當勞180狗卡"), heard)
    res = bk.handle_audio(b"x", user_id=USER)
    assert (res.status, res.data["reason"]) == ("cancelled", "noise_or_empty")


@pytest.mark.parametrize("heard", ["我們剛進去", "好，謝謝", "嗨"])
def test_disagreeing_transcripts_are_not_booked_and_user_is_told(monkeypatch, bk, heard) -> None:
    _stub_audio(monkeypatch, bk, _booking("麥當勞180狗卡"), {"has_speech": True, "transcript": heard})
    res = bk.handle_audio(b"x", user_id=USER)
    assert res.status == "clarify"
    assert "未寫入" in res.reply_text


def test_failed_verification_is_not_booked(monkeypatch, bk) -> None:
    _stub_audio(monkeypatch, bk, _booking("麥當勞180狗卡"), RuntimeError("503"))
    res = bk.handle_audio(b"x", user_id=USER)
    assert res.status == "clarify"
    assert "未寫入" in res.reply_text


@pytest.mark.parametrize("heard", ["麥當勞一百八狗卡", "麥當勞108個卡", "麥當勞一百八卡"])
def test_real_speech_with_transcription_wobble_is_booked(monkeypatch, bk, heard) -> None:
    _stub_audio(monkeypatch, bk, _booking("麥當勞180狗卡"), {"has_speech": True, "transcript": heard})
    res = bk.handle_audio(b"x", user_id=USER, dry_run=True)
    assert res.status == "ok"
    assert res.data["entries"][0]["品項"] == "麥當勞"


def test_undecodable_audio_has_no_peak() -> None:
    assert audio_guard.measure_peak_db(b"not audio") is None


def _cashflow(bk, monkeypatch, **fields):
    monkeypatch.setattr(bk, "_call_gemini", lambda **kw: ({"intent": "cashflow", **fields}, "m"))
    return bk.handle_text("x", user_id=USER, dry_run=True)


def _legs(res):
    return [(e["交易類型"], e["付款方式"], e["原幣金額"], e["原幣別"], e["分類"], e["必要性"]) for e in res.data["entries"]]


def test_top_up_is_a_transfer_into_the_stored_value_card(monkeypatch, bk) -> None:
    res = _cashflow(
        bk, monkeypatch, cashflow_type="transfer", from_account="大戶", to_account="摩斯卡",
        amount=500, item="摩斯卡儲值", normalized_text="大戶信用卡儲值MOS卡 500",
    )
    assert _legs(res) == [
        ("轉帳", "大戶信用卡", 500, "TWD", "系統/轉帳", "N/A"),
        ("收入", "MOS 卡", 500, "TWD", "系統/轉帳", "N/A"),
    ]
    assert {e["品項"] for e in res.data["entries"]} == {"摩斯卡儲值"}


def test_card_payment_and_withdrawal_legs(monkeypatch, bk) -> None:
    res = _cashflow(bk, monkeypatch, cashflow_type="card_payment", from_account="合庫", to_account="富邦 Costco", amount=8857, item="繳富邦卡費")
    assert [leg[:2] + leg[4:5] for leg in _legs(res)] == [
        ("轉帳", "合庫", "系統/繳卡費"), ("收入", "富邦 Costco", "系統/繳卡費"),
    ]
    res = _cashflow(bk, monkeypatch, cashflow_type="withdrawal", from_account="台新 Richart", amount=5000, item="台新提款")
    assert [leg[:2] + leg[4:5] for leg in _legs(res)] == [
        ("提款", "台新 Richart", "系統/提款"), ("收入", "現金", "系統/提款"),
    ]


@pytest.mark.parametrize(
    "fields",
    [
        {"normalized_text": "合庫繳富邦卡費 8857"},
        {"cashflow_type": "transfer", "to_account": "摩斯卡", "amount": 500, "normalized_text": "摩斯卡儲值 500"},
    ],
)
def test_cashflow_is_never_downgraded_to_an_expense(monkeypatch, bk, fields) -> None:
    res = _cashflow(bk, monkeypatch, **fields)
    assert res.status == "clarify"


@pytest.mark.parametrize("text", ["大戶轉帳到摩斯卡 500", "大戶信用卡儲值MOS卡 500"])
def test_text_only_transfer_still_works(monkeypatch, bk, text) -> None:
    res = _cashflow(bk, monkeypatch, normalized_text=text)
    assert [leg[:2] for leg in _legs(res)] == [("轉帳", "大戶信用卡"), ("收入", "MOS 卡")]
