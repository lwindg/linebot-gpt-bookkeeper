# -*- coding: utf-8 -*-

from app.shared.payment_resolver import detect_payment_method, normalize_payment_method


def test_normalize_payment_method_supports_max_aliases_case_insensitive() -> None:
    assert normalize_payment_method("MAX") == "MAX"
    assert normalize_payment_method("maicoin") == "MAX"
    assert normalize_payment_method("MaiCoin") == "MAX"
    assert normalize_payment_method("Maicoin") == "MAX"


def test_normalize_payment_method_supports_bitcoin_aliases_case_insensitive() -> None:
    assert normalize_payment_method("比特幣") == "比特幣"
    assert normalize_payment_method("bitcoin") == "比特幣"
    assert normalize_payment_method("BTC") == "比特幣"
    assert normalize_payment_method("xbt") == "比特幣"


def test_detect_payment_method_supports_max_and_bitcoin_aliases() -> None:
    assert detect_payment_method("午餐 120 MAX") == "MAX"
    assert detect_payment_method("轉入 maicoin 2000") == "MAX"
    assert detect_payment_method("買幣 BTC 300") == "比特幣"
    assert detect_payment_method("定投 xbt 1000") == "比特幣"


def test_stored_value_cards_canonical_and_safe_detection() -> None:
    from app.shared.payment_resolver import _get_canonical_methods

    methods = _get_canonical_methods()
    assert "星巴克" in methods
    assert "悠遊卡" in methods
    assert "MOS 卡" in methods

    assert normalize_payment_method("星巴克") == "星巴克"
    assert normalize_payment_method("星巴克隨行卡") == "星巴克"
    assert normalize_payment_method("悠遊卡") == "悠遊卡"
    assert normalize_payment_method("MOS 卡") == "MOS 卡"
    assert normalize_payment_method("摩斯卡") == "MOS 卡"

    # Buying Starbucks paid with Line Pay must still detect Line Pay (not 星巴克)
    assert detect_payment_method("今天買了星巴克咖啡花了150元 Line Pay") == "Line Pay"
    assert detect_payment_method("星巴克隨行卡 140") == "星巴克"
    assert detect_payment_method("搭捷運 悠遊卡 30") == "悠遊卡"


def test_shopee_account_canonical_and_safe_detection() -> None:
    from app.shared.payment_resolver import _get_canonical_methods

    methods = _get_canonical_methods()
    assert "蝦皮" in methods

    assert normalize_payment_method("蝦皮") == "蝦皮"
    assert normalize_payment_method("蝦皮錢包") == "蝦皮"
    assert normalize_payment_method("蝦皮帳戶") == "蝦皮"
    assert normalize_payment_method("蝦皮餘額") == "蝦皮"
    assert normalize_payment_method("Shopee") == "蝦皮"
    assert normalize_payment_method("Shopee Pay") == "蝦皮"

    # Buying on Shopee with another card must still detect that card (not 蝦皮)
    assert detect_payment_method("蝦皮買衛生紙 300 狗卡") == "台新狗卡"
    assert detect_payment_method("蝦皮買衣服 500") is None
    assert detect_payment_method("買衛生紙 300 蝦皮錢包") == "蝦皮"
    assert detect_payment_method("買衛生紙 300 ShopeePay") == "蝦皮"
