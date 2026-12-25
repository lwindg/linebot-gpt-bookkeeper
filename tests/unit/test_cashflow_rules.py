# -*- coding: utf-8 -*-

import pytest

from app.cashflow_rules import infer_top_up_accounts, infer_transfer_accounts, infer_transfer_mode
from app.gpt_processor import process_multi_expense_gpt_only
from app.processor import process_with_parser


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


def test_infer_transfer_accounts_supports_stored_value_cards() -> None:
    assert infer_transfer_accounts("大戶轉帳到摩斯卡 500") == ("大戶信用卡", "MOS 卡")
    assert infer_transfer_accounts("合庫轉帳到悠遊卡 500") == ("合庫", "悠遊卡")
    assert infer_transfer_accounts("大戶轉帳到星巴克 500") == ("大戶信用卡", "星巴克")


def test_infer_transfer_accounts_supports_shopee() -> None:
    assert infer_transfer_accounts("合庫轉帳到蝦皮 1000") == ("合庫", "蝦皮")
    assert infer_transfer_mode("合庫轉帳到蝦皮 1000") == "account"
    assert infer_transfer_accounts("蝦皮轉帳到合庫 500") == ("蝦皮", "合庫")
    assert infer_transfer_mode("蝦皮轉帳到合庫 500") == "account"
    assert infer_transfer_accounts("蝦皮錢包轉到台新 Richart 800") == ("蝦皮", "台新 Richart")


@pytest.mark.parametrize(
    "message, expected",
    [
        ("摩斯卡儲值500元大戶", ("大戶信用卡", "MOS 卡")),
        ("大戶儲值摩斯卡 500", ("大戶信用卡", "MOS 卡")),
        ("12/4 星巴克隨行卡儲值 500 大戶", ("大戶信用卡", "星巴克")),
        ("摩斯卡儲值 500 現金", ("現金", "MOS 卡")),
        ("Line Pay 儲值 2000 合庫", ("合庫", "Line Pay")),
        ("星巴克儲值 500 Line Pay", ("Line Pay", "星巴克")),
    ],
)
def test_top_up_direction_ignores_word_order(message, expected) -> None:
    assert infer_top_up_accounts(message) == expected


@pytest.mark.parametrize(
    "message",
    [
        "12/4 悠遊卡加值 500 華南紅",
        "寶可夢儲值 150 大戶",
        "eTag 儲值 400 狗卡",
        "蝦皮買寶可夢儲值 300 狗卡",
        "摩斯早餐 205 摩斯卡",
        "咖啡 120 星巴克儲值金",
        "摩斯卡儲值 500",
        "午餐 120 現金，摩斯卡儲值 500 大戶",
    ],
)
def test_non_transfer_top_ups_are_left_alone(message) -> None:
    assert infer_top_up_accounts(message) is None


def test_top_up_books_two_legs_on_both_line_paths() -> None:
    for result in (
        process_with_parser("摩斯卡儲值500元大戶", skip_gpt=True),
        process_multi_expense_gpt_only("摩斯卡儲值500元大戶"),
    ):
        assert result.intent == "cashflow_intents"
        assert [(e.交易類型, e.付款方式, e.原幣金額, e.分類) for e in result.entries] == [
            ("轉帳", "大戶信用卡", 500, "系統/轉帳"),
            ("收入", "MOS 卡", 500, "系統/轉帳"),
        ]
