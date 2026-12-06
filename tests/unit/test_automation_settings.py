# -*- coding: utf-8 -*-
"""Unit tests for automation settings, local PDF password store, and /settings APIs."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from app.dashboard_app import create_dashboard_app
from app.services.automation_settings import (
    candidate_passwords_for_source,
    delete_recurring_rule,
    get_pdf_password_status,
    list_recurring_rules,
    match_recurring_rule,
    save_automation_config,
    save_reporting_scope_update,
    update_pdf_passwords,
    upsert_recurring_rule,
)


def test_recurring_rule_crud_and_matching(tmp_path: Path):
    rules_path = tmp_path / "automation_rules.yaml"
    save_automation_config({"version": "1.0", "recurring_rules": [], "statement_sources": []}, rules_path)

    r1 = upsert_recurring_rule(
        {
            "name": "合庫 → Richart",
            "mode": "self_transfer",
            "source_account": "合庫",
            "target_account": "台新 Richart",
            "match_keywords": "812, 1234",
            "expected_day": 5,
            "expected_amount": 10000,
        },
        path=rules_path,
    )
    r2 = upsert_recurring_rule(
        {
            "name": "每月公益捐款",
            "mode": "external_expense",
            "source_account": "合庫",
            "match_keywords": ["兒福聯盟", "公益"],
            "expected_day": 10,
            "expected_amount": 1000,
            "category": "個人/公益",
            "necessity": "必要日常支出",
        },
        path=rules_path,
    )

    assert len(list_recurring_rules(rules_path)) == 2
    assert r1["category"] == "系統/轉帳"
    assert r1["necessity"] == "N/A"
    assert r2["target_account"] == ""
    assert r2["category"] == "個人/公益"

    m1 = match_recurring_rule(
        payment_method="合庫",
        searchable_text="轉入行：812 帳號：***1234 金額 10,000",
        amount=10000,
        rules=list_recurring_rules(rules_path),
    )
    assert m1 is not None and m1["id"] == r1["id"]

    m2 = match_recurring_rule(
        payment_method="合庫",
        searchable_text="定期扣款 兒福聯盟 1,000元",
        amount=1000,
        rules=list_recurring_rules(rules_path),
    )
    assert m2 is not None and m2["id"] == r2["id"]

    assert delete_recurring_rule(r1["id"], path=rules_path) is True
    assert len(list_recurring_rules(rules_path)) == 1


def test_recurring_rule_validation(tmp_path: Path):
    rules_path = tmp_path / "automation_rules.yaml"
    with pytest.raises(ValueError, match="轉入帳戶"):
        upsert_recurring_rule(
            {"name": "bad", "mode": "self_transfer", "source_account": "合庫", "match_keywords": "812"},
            path=rules_path,
        )
    with pytest.raises(ValueError, match="不能相同"):
        upsert_recurring_rule(
            {
                "name": "same",
                "mode": "self_transfer",
                "source_account": "合庫",
                "target_account": "合庫",
                "match_keywords": "812",
            },
            path=rules_path,
        )


def test_pdf_password_store_permissions_and_masking(tmp_path: Path):
    pw_path = tmp_path / "bank-pdf.passwords.json"
    update_pdf_passwords(
        default_password="A123456789",
        bank_overrides={"fubon_cc": "19900101"},
        password_path=pw_path,
    )

    mode = stat.S_IMODE(os.stat(pw_path).st_mode)
    assert mode == 0o600

    status = get_pdf_password_status(password_path=pw_path)
    assert status["has_default"] is True
    assert "A123456789" not in str(status)
    assert "19900101" not in str(status)
    assert status["default_masked"].startswith("A1") and status["default_masked"].endswith("89")

    cands_fubon = candidate_passwords_for_source("fubon_cc", password_path=pw_path)
    assert cands_fubon[0] == "19900101"
    assert "A123456789" in cands_fubon
    assert "a123456789" in cands_fubon


def test_settings_and_statements_web_endpoints(tmp_path: Path):
    db_path = tmp_path / "ledger.db"
    rules_path = tmp_path / "automation_rules.yaml"
    pw_path = tmp_path / "pw.json"
    rep_path = tmp_path / "reporting.yaml"

    save_automation_config({"version": "1.0", "recurring_rules": [], "statement_sources": []}, rules_path)
    rep_path.write_text(
        "version: '1.0'\ndefault_scope: personal\nscopes:\n  personal:\n    label: 個人財務\n    exclude_accounts: []\n    exclude_projects: []\n",
        encoding="utf-8",
    )

    app = create_dashboard_app(
        db_path,
        rules_path=rules_path,
        password_path=pw_path,
        reporting_path=rep_path,
    )
    client = app.test_client()

    assert client.get("/settings").status_code == 200
    assert client.get("/statements").status_code == 200

    # Create rule via POST
    resp = client.post(
        "/api/settings/rules",
        json={
            "name": "合庫 → 大戶網銀",
            "mode": "self_transfer",
            "source_account": "合庫",
            "target_account": "大戶網銀",
            "match_keywords": "807, 5678",
            "expected_day": 5,
            "expected_amount": 20000,
        },
    )
    assert resp.status_code == 200
    assert len(resp.get_json()["rules"]) == 1

    # Save password via POST and verify GET never returns plaintext
    p_resp = client.post("/api/settings/pdf-passwords", json={"default_password": "B222333444"})
    assert p_resp.status_code == 200
    g_resp = client.get("/api/settings/pdf-passwords")
    assert g_resp.status_code == 200
    assert "B222333444" not in g_resp.get_data(as_text=True)

    # Update scope
    s_resp = client.put(
        "/api/settings/scopes/personal",
        json={"exclude_accounts": ["合庫-家人"], "exclude_projects": ["社團"]},
    )
    assert s_resp.status_code == 200
    assert "合庫-家人" in s_resp.get_json()["config"]["scopes"]["personal"]["exclude_accounts"]

    # Helper sanity check
    updated = save_reporting_scope_update("personal", exclude_accounts=[], path=rep_path)
    assert "exclude_accounts" not in updated["scopes"]["personal"]
