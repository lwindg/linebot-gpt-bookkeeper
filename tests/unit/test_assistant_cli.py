# -*- coding: utf-8 -*-

from app.assistant_cli import (
    _apply_deterministic_keyword_categories,
    _bank_supported,
    _is_needs_llm_entry,
    _normalize_bank_name,
)
from app.gpt.types import BookkeepingEntry


def _entry_with_category(category=None) -> BookkeepingEntry:
    return BookkeepingEntry(
        intent="bookkeeping",
        日期="2026-02-27",
        時間=None,
        品項="測試",
        原幣別="TWD",
        原幣金額=100.0,
        匯率=1.0,
        付款方式="現金",
        交易ID="T1",
        明細說明="",
        分類=category,
        交易類型="支出",
        專案="日常",
        必要性="必要日常支出",
        代墊狀態="無",
        收款支付對象="",
        附註="",
    )


def test_apply_deterministic_keyword_categories_meal(monkeypatch) -> None:
    def fake_rules():
        return {
            "rules": {
                "meal_three_layer": {
                    "patterns": [
                        {"pattern": "早餐", "category": "家庭/餐飲/早餐"},
                    ]
                }
            }
        }

    monkeypatch.setattr(
        "app.assistant_cli._load_classifications_yaml",
        fake_rules,
    )

    entries = [_entry_with_category(None), _entry_with_category("家庭/點心")]
    _apply_deterministic_keyword_categories(entries, text="早餐80")

    assert entries[0].分類 == "家庭/餐飲/早餐"
    assert entries[1].分類 == "家庭/點心"


def test_apply_deterministic_keyword_categories_food_rules(monkeypatch) -> None:
    def fake_rules():
        return {
            "rules": {
                "food_beverages": [
                    {"pattern": "咖啡", "category": "家庭/飲品"},
                ]
            }
        }

    monkeypatch.setattr(
        "app.assistant_cli._load_classifications_yaml",
        fake_rules,
    )

    entries = [_entry_with_category(None)]
    _apply_deterministic_keyword_categories(entries, text="咖啡50")

    assert entries[0].分類 == "家庭/飲品"


def test_normalize_bank_name_supports_huanan() -> None:
    assert _normalize_bank_name("台新") == "台新"
    assert _normalize_bank_name("taishin") == "台新"
    assert _normalize_bank_name("華南") == "華南"
    assert _normalize_bank_name("華南銀行") == "華南"
    assert _normalize_bank_name("huanan") == "華南"
    assert _normalize_bank_name("富邦") == "富邦"
    assert _normalize_bank_name("台北富邦") == "富邦"
    assert _normalize_bank_name("fubon") == "富邦"
    assert _normalize_bank_name("永豐") == "永豐"
    assert _normalize_bank_name("永豐銀行") == "永豐"
    assert _normalize_bank_name("sinopac") == "永豐"
    assert _normalize_bank_name("聯邦") == "聯邦"
    assert _normalize_bank_name("聯邦銀行") == "聯邦"
    assert _normalize_bank_name("union") == "聯邦"


def test_bank_supported_uses_credit_card_config(monkeypatch) -> None:
    monkeypatch.setattr("app.assistant_cli.get_bank_config", lambda bank: object() if bank in ("台新", "華南", "富邦", "永豐", "聯邦") else None)

    assert _bank_supported("台新") is True
    assert _bank_supported("華南") is True
    assert _bank_supported("富邦") is True
    assert _bank_supported("永豐") is True
    assert _bank_supported("聯邦") is True
    assert _bank_supported("unknown") is False


def test_expense_without_explicit_necessity_needs_llm() -> None:
    entry = _entry_with_category("家庭/飲品/咖啡")
    entry.必要性 = None

    assert _is_needs_llm_entry(entry) is True


def test_expense_with_explicit_necessity_is_resolved() -> None:
    entry = _entry_with_category("家庭/飲品/咖啡")
    entry.必要性 = "想吃想買但合理"

    assert _is_needs_llm_entry(entry) is False


def test_ingest_mixed_payment_and_colloquial_batch_dry_run(monkeypatch, capsys) -> None:
    import json
    from app.assistant_cli import main as cli_main

    class DummyLock:
        def __init__(self, user_id):
            self.user_id = user_id

        def get_project_lock(self):
            return None

        def get_payment_lock(self):
            return "現金"

        def get_currency_lock(self):
            return None

    monkeypatch.setattr("app.assistant_cli.LockService", DummyLock)

    payload = {
        "entries": [
            {
                "品項": "煎包和地瓜球",
                "原幣金額": 250,
                "分類": "家庭/點心",
                "必要性": "想吃想買但合理",
            },
            {
                "品項": "拿鐵",
                "原幣金額": 120,
                "付款方式": "狗卡",
                "分類": "家庭/飲品",
                "必要性": "想吃想買但合理",
                "日期": "2026-12-01",
            },
        ]
    }
    rc = cli_main(
        [
            "ingest",
            "--user-id",
            "1000000001",
            "--entries-json",
            json.dumps(payload, ensure_ascii=False),
            "--dry-run",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "dry_run"
    assert out["result"]["count"] == 2
    e0, e1 = out["result"]["entries"]
    # First entry inherits payment lock ("現金"), second normalizes "狗卡" -> "台新狗卡"
    assert e0["付款方式"] == "現金"
    assert e1["付款方式"] == "台新狗卡"
    assert e1["日期"] == "2026-12-01"
    assert e0["交易ID"].endswith("-01")
    assert e1["交易ID"].endswith("-02")


def test_ingest_rejects_invalid_category_or_necessity(monkeypatch, capsys) -> None:
    import json
    from app.assistant_cli import main as cli_main

    class DummyLock:
        def __init__(self, user_id):
            pass

        def get_project_lock(self):
            return None

        def get_payment_lock(self):
            return None

        def get_currency_lock(self):
            return None

    monkeypatch.setattr("app.assistant_cli.LockService", DummyLock)

    bad_cat = [{"品項": "測試", "原幣金額": 50, "分類": "不存在/分類", "必要性": "必要日常支出"}]
    rc = cli_main(["ingest", "--user-id", "u1", "--entries-json", json.dumps(bad_cat, ensure_ascii=False), "--dry-run"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "error"

    bad_nec = [{"品項": "測試", "原幣金額": 50, "分類": "家庭/食材"}]
    rc2 = cli_main(["ingest", "--user-id", "u1", "--entries-json", json.dumps(bad_nec, ensure_ascii=False), "--dry-run"])
    assert rc2 == 1
    out2 = json.loads(capsys.readouterr().out)
    assert out2["status"] == "error"
    assert "必要性" in out2["error"]["message"]


def test_lock_set_status_clear(monkeypatch, capsys) -> None:
    import json
    from app.assistant_cli import main as cli_main

    state = {"payment": None, "project": None, "currency": None, "reconcile": None}

    class FakeLock:
        def __init__(self, user_id):
            pass

        def get_payment_lock(self):
            return state["payment"]

        def set_payment_lock(self, val):
            state["payment"] = val

        def remove_payment_lock(self):
            state["payment"] = None

        def get_project_lock(self):
            return state["project"]

        def resolve_project_name(self, name):
            return (name, None)

        def set_project_lock(self, val):
            state["project"] = val

        def remove_project_lock(self):
            state["project"] = None

        def get_currency_lock(self):
            return state["currency"]

        def set_currency_lock(self, val):
            state["currency"] = val

        def remove_currency_lock(self):
            state["currency"] = None

        def get_reconcile_lock(self):
            return state["reconcile"]

        def remove_all_locks(self):
            for k in state:
                state[k] = None

    monkeypatch.setattr("app.assistant_cli.LockService", FakeLock)

    assert cli_main(["lock", "set", "--user-id", "1000000001", "--payment", "狗卡"]) == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["status"] == "ok"
    assert out1["result"]["payment"] == "台新狗卡"

    assert cli_main(["lock", "status", "--user-id", "1000000001"]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["result"]["payment"] == "台新狗卡"

    assert cli_main(["lock", "clear", "--user-id", "1000000001", "--all"]) == 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3["result"]["payment"] is None
