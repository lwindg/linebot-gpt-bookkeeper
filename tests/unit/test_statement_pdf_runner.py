# -*- coding: utf-8 -*-
"""Unit tests for local PDF decryption, attachment discovery, and DBS card config."""

from __future__ import annotations

import io

from pypdf import PdfWriter

from app.services.statement_pdf_runner import (
    decrypt_pdf_bytes,
    find_matching_notion_statements,
    find_pdf_attachments,
    infer_period_from_metadata,
    map_card_hint_with_section_map,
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
