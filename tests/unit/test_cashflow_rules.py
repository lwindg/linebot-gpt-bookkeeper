# -*- coding: utf-8 -*-

from app.cashflow_rules import infer_transfer_accounts, infer_transfer_mode


def test_infer_transfer_accounts_supports_dawho_netbank_to_card() -> None:
    source, target = infer_transfer_accounts("大戶網銀繳卡費到大戶信用卡 23003")
    assert source == "大戶網銀"
    assert target == "大戶信用卡"


def test_infer_transfer_accounts_supports_max_aliases() -> None:
    source, target = infer_transfer_accounts("合庫轉帳到MAX 30000")
    assert source == "合庫"
    assert target == "MAX"

    source2, target2 = infer_transfer_accounts("合庫轉帳到MaiCoin 30000")
    assert source2 == "合庫"
    assert target2 == "MAX"


def test_infer_transfer_accounts_supports_shopee() -> None:
    assert infer_transfer_accounts("合庫轉帳到蝦皮 1000") == ("合庫", "蝦皮")
    assert infer_transfer_mode("合庫轉帳到蝦皮 1000") == "account"
    assert infer_transfer_accounts("蝦皮轉帳到合庫 500") == ("蝦皮", "合庫")
    assert infer_transfer_mode("蝦皮轉帳到合庫 500") == "account"
    assert infer_transfer_accounts("蝦皮錢包轉到台新 Richart 800") == ("蝦皮", "台新 Richart")
