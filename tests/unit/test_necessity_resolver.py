from app.shared.necessity_resolver import is_allowed_necessity, normalize_necessity


def test_impulse_purchase_is_a_canonical_necessity_value() -> None:
    assert is_allowed_necessity("衝動購物（提醒）") is True
    assert normalize_necessity("衝動購物（提醒）", tx_type="支出") == "衝動購物（提醒）"


def test_missing_value_is_not_an_explicit_necessity_choice() -> None:
    assert is_allowed_necessity(None) is False
    assert is_allowed_necessity("") is False
