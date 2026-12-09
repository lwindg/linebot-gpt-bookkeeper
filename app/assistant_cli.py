# -*- coding: utf-8 -*-
"""OpenClaw assistant CLI.

This CLI is intended for local, deterministic-first bookkeeping flows triggered
by OpenClaw chat (e.g. `/bk ...`).

Design goals:
- Reuse the repo's parser/enricher/converter and Notion write path.
- Support a `--no-llm` mode that never calls OpenAI.
- When deterministic resolution is insufficient, emit `needs_llm` with a draft
  payload for OpenClaw to fill, then call `apply` to write via the repo.

NOTE: LINE bot routing remains unchanged. This CLI is a separate local entry.
"""

from __future__ import annotations

import argparse
import ast
import json
import math
import re
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from app.gpt.types import BookkeepingEntry
from app.processor import process_with_parser
from app.pipeline.normalize import build_batch_id, assign_transaction_ids
from app.services.webhook_sender import send_multiple_webhooks, send_to_webhook
from app.services.kv_store import KVStore
from app.services.notion_service import NotionService
from app.services.lock_service import LockService
from app.services.exchange_rate import ExchangeRateService
from app.services.statement_image_handler import (
    StatementVisionError,
    TaishinStatementLine,
    extract_taishin_statement_lines,
    extract_huanan_statement_lines,
    extract_fubon_statement_lines,
    extract_sinopac_statement_lines,
    extract_union_statement_lines,
    extract_taishin_statement_text,
    build_ocr_preview,
    append_statement_note,
    ensure_cc_statement_page,
    notion_create_cc_statement_lines,
    detect_statement_date_anomaly,
    _normalize_statement_date,
)
from app.services.reconcile_statement import reconcile_statement, format_reconcile_summary
from app.services.reconcile_statement import _notion_query, _notion_get_page, _notion_patch_page
from app.shared.credit_card_config import get_bank_config
from app.shared.category_resolver import resolve_category_input
from app.shared.necessity_resolver import is_allowed_necessity, normalize_necessity
from app.shared.payment_resolver import normalize_payment_method, _get_canonical_methods
from app.config import NOTION_CC_STATEMENT_LINES_DB_ID, NOTION_DATABASE_ID


_NEEDS_LLM_CATEGORIES = {None, "", "未分類", "N/A"}
_ASSISTANT_LAST_CREATED_KEY = "assistant_last_created:{user_id}"
_CC_AUTO_POST_KEY = "cc:auto:{statement_id}:{line_id}:{rule}"


def _load_classifications_yaml() -> dict:
    config_path = Path(__file__).resolve().parent / "config" / "classifications.yaml"
    if not config_path.exists():
        return {}
    with open(config_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _apply_deterministic_keyword_categories(entries: list[BookkeepingEntry], *, text: str) -> None:
    """Best-effort category fill for --no-llm mode.

    Uses keyword/regex rules from app/config/classifications.yaml under:
    - rules.food_beverages (or legacy rules.beverages_snacks)
    - rules.meal_three_layer.patterns

    Only fills entries whose category is missing.
    """

    data = _load_classifications_yaml()
    rules = (data.get("rules") or {}) if isinstance(data, dict) else {}

    # 1) Meal three-layer exact patterns (早餐/午餐/晚餐)
    meal = rules.get("meal_three_layer") or {}
    patterns = meal.get("patterns") or []
    for p in patterns:
        pat = p.get("pattern")
        cat = p.get("category")
        if not pat or not cat:
            continue
        try:
            if re.search(pat, text):
                for e in entries:
                    if e.分類 in _NEEDS_LLM_CATEGORIES:
                        e.分類 = cat
        except re.error:
            # ignore invalid regex patterns
            continue

    # 2) Food / beverages / fruit keywords
    food_rules = rules.get("food_beverages") or rules.get("beverages_snacks") or []
    for r in food_rules:
        pat = r.get("pattern")
        cat = r.get("category")
        if not pat or not cat:
            continue
        try:
            if re.search(pat, text):
                for e in entries:
                    if e.分類 in _NEEDS_LLM_CATEGORIES:
                        e.分類 = cat
        except re.error:
            continue


def _entry_to_dict(entry: BookkeepingEntry) -> dict[str, Any]:
    d = asdict(entry)
    # Remove fields that are not part of the stable contract
    d.pop("response_text", None)
    return d


def _print_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    sys.stdout.write("\n")


def _is_needs_llm_entry(entry: BookkeepingEntry) -> bool:
    # Cashflow categories are fixed by enricher; if still missing, treat as needs_llm.
    if entry.分類 in _NEEDS_LLM_CATEGORIES:
        # Income may be fixed to 收入/其他, but keep the rule generic.
        return True
    if entry.交易類型 == "支出" and not is_allowed_necessity(entry.必要性):
        return True
    return False


def cmd_bk(args: argparse.Namespace) -> int:
    user_id = args.user_id
    text = args.text.strip()
    dry_run = bool(args.dry_run)

    result = process_with_parser(text, skip_gpt=bool(args.no_llm), user_id=user_id)

    if result.intent == "error":
        _print_json(
            {
                "status": "error",
                "error": {
                    "message": result.error_message,
                    "reason": result.error_reason,
                },
            }
        )
        return 1

    entries = list(result.entries or [])
    if not entries:
        _print_json({"status": "error", "error": {"message": "no entries", "reason": "empty"}})
        return 1

    # Deterministic category fill for --no-llm mode (keyword rules from YAML)
    if bool(args.no_llm):
        _apply_deterministic_keyword_categories(entries, text=text)
        # The deterministic parser cannot infer a user's spending intent.
        # Leave expense necessity unresolved so the OpenClaw model must make
        # an explicit choice instead of silently writing the old default.
        for entry in entries:
            if entry.交易類型 == "支出":
                entry.必要性 = None

    # If any entry lacks a resolved category, ask OpenClaw to fill it.
    if any(_is_needs_llm_entry(e) for e in entries):
        _print_json(
            {
                "status": "needs_llm",
                "draft": {
                    "user_id": user_id,
                    "source_text": text,
                    "entries": [
                        {
                            "日期": e.日期,
                            "時間": e.時間,
                            "品項": e.品項,
                            "原幣別": e.原幣別,
                            "原幣金額": e.原幣金額,
                            "匯率": e.匯率,
                            "付款方式": e.付款方式,
                            "交易ID": e.交易ID,
                            "明細說明": e.明細說明,
                            "分類": None if e.分類 in _NEEDS_LLM_CATEGORIES else e.分類,
                            "交易類型": e.交易類型,
                            "專案": e.專案,
                            "必要性": e.必要性,
                            "代墊狀態": e.代墊狀態,
                            "收款支付對象": e.收款支付對象,
                            "附註": e.附註,
                        }
                        for e in entries
                    ],
                },
            }
        )
        return 0

    # Deterministic: write immediately (1B policy)
    if dry_run:
        transaction_ids = [e.交易ID for e in entries if e.交易ID]
        _print_json(
            {
                "status": "dry_run",
                "result": {
                    "count": len(entries),
                    "transaction_ids": transaction_ids,
                    "entries": [_entry_to_dict(e) for e in entries],
                },
            }
        )
        return 0

    ok = True
    if len(entries) == 1:
        ok = send_to_webhook(entries[0], user_id=user_id)
    else:
        success, failure = send_multiple_webhooks(entries, user_id=user_id)
        ok = failure == 0

    transaction_ids = [e.交易ID for e in entries if e.交易ID]
    if ok and user_id and transaction_ids:
        KVStore().set(
            _ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id),
            {"transaction_ids": transaction_ids},
            ttl=1800,
        )
    if ok:
        _best_effort_sync_local_cache(entries)

    _print_json(
        {
            "status": "created" if ok else "failed",
            "result": {
                "count": len(entries),
                "transaction_ids": transaction_ids,
                "entries": [
                    {
                        "日期": e.日期,
                        "品項": e.品項,
                        "原幣別": e.原幣別,
                        "金額": e.原幣金額,
                        "匯率": e.匯率,
                        "付款方式": e.付款方式,
                        "分類": e.分類,
                        "必要性": e.必要性,
                        "專案": e.專案,
                        "交易類型": e.交易類型,
                        "交易ID": e.交易ID,
                    }
                    for e in entries
                ],
            },
        }
    )
    return 0 if ok else 1


def _draft_to_entries(draft: dict[str, Any]) -> list[BookkeepingEntry]:
    raw_entries = draft.get("entries") or []
    out: list[BookkeepingEntry] = []
    for item in raw_entries:
        entry = BookkeepingEntry(intent="bookkeeping")
        for k, v in item.items():
            if hasattr(entry, k):
                setattr(entry, k, v)
        out.append(entry)
    return out


def _read_json_arg(raw_arg: str | None, *, use_stdin: bool = False) -> Any:
    if use_stdin or (raw_arg is not None and raw_arg.strip() == "-"):
        raw = sys.stdin.read()
    else:
        raw = raw_arg or ""
    return json.loads(raw)


def _normalize_date_str(value: Any, *, today_str: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return today_str
    # Accept YYYY-MM-DD or YYYY/MM/DD
    m = re.fullmatch(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})", raw)
    if not m:
        raise ValueError(f"invalid date format (expected YYYY-MM-DD): {raw}")
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    dt = datetime(year, month, day)
    return dt.strftime("%Y-%m-%d")


def _normalize_time_str(value: Any) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", raw)
    if not m:
        raise ValueError(f"invalid time format (expected HH:MM or HH:MM:SS): {raw}")
    hour, minute, second = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        raise ValueError(f"time out of range: {raw}")
    return f"{hour:02d}:{minute:02d}:{second:02d}"


_ALLOWED_TX_TYPES = {"支出", "收入", "轉帳", "提款"}
_ALLOWED_ADVANCE_STATUS = {"無", "代墊", "需支付", "不索取"}


def _best_effort_sync_local_cache(entries: list[BookkeepingEntry]) -> None:
    """If local SQLite analytics cache exists, upsert newly written entries."""
    try:
        from app.services.local_ledger import upsert_bookkeeping_entries_if_exists

        upsert_bookkeeping_entries_if_exists(entries)
    except Exception:
        pass


def cmd_apply(args: argparse.Namespace) -> int:
    user_id = args.user_id
    dry_run = bool(args.dry_run)

    try:
        draft = _read_json_arg(args.draft_json, use_stdin=bool(getattr(args, "draft_stdin", False)))
    except Exception as e:
        _print_json({"status": "error", "error": {"message": f"invalid draft_json: {e}", "reason": "bad_json"}})
        return 1

    entries = _draft_to_entries(draft)
    if not entries:
        _print_json({"status": "error", "error": {"message": "empty draft entries", "reason": "empty"}})
        return 1

    # Validate category paths (do not create new categories).
    for e in entries:
        if not e.分類 or e.分類 in _NEEDS_LLM_CATEGORIES:
            _print_json({"status": "error", "error": {"message": "missing category", "reason": "missing_category"}})
            return 1
        try:
            e.分類 = resolve_category_input(e.分類, original_category=None)
        except Exception as ex:
            _print_json(
                {
                    "status": "error",
                    "error": {
                        "message": f"invalid category: {e.分類}",
                        "reason": "invalid_category",
                        "detail": str(ex),
                    },
                }
            )
            return 1

        if e.交易類型 == "支出":
            if not is_allowed_necessity(e.必要性):
                _print_json(
                    {
                        "status": "error",
                        "error": {
                            "message": "missing or invalid necessity",
                            "reason": "invalid_necessity",
                        },
                    }
                )
                return 1
            e.必要性 = normalize_necessity(e.必要性, tx_type="支出")

    if dry_run:
        transaction_ids = [e.交易ID for e in entries if e.交易ID]
        _print_json(
            {
                "status": "dry_run",
                "result": {
                    "count": len(entries),
                    "transaction_ids": transaction_ids,
                    "entries": [_entry_to_dict(e) for e in entries],
                },
            }
        )
        return 0

    ok = True
    if len(entries) == 1:
        ok = send_to_webhook(entries[0], user_id=user_id)
    else:
        success, failure = send_multiple_webhooks(entries, user_id=user_id)
        ok = failure == 0

    transaction_ids = [e.交易ID for e in entries if e.交易ID]
    if ok and user_id and transaction_ids:
        KVStore().set(
            _ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id),
            {"transaction_ids": transaction_ids},
            ttl=1800,
        )
    if ok:
        _best_effort_sync_local_cache(entries)

    _print_json(
        {
            "status": "created" if ok else "failed",
            "result": {
                "count": len(entries),
                "transaction_ids": transaction_ids,
                "entries": [
                    {
                        "日期": e.日期,
                        "品項": e.品項,
                        "原幣別": e.原幣別,
                        "金額": e.原幣金額,
                        "匯率": e.匯率,
                        "付款方式": e.付款方式,
                        "分類": e.分類,
                        "必要性": e.必要性,
                        "專案": e.專案,
                        "交易類型": e.交易類型,
                        "交易ID": e.交易ID,
                    }
                    for e in entries
                ],
            },
        }
    )
    return 0 if ok else 1


_AMOUNT_EXPR_TRANS = str.maketrans(
    {
        "０": "0",
        "１": "1",
        "２": "2",
        "３": "3",
        "４": "4",
        "５": "5",
        "６": "6",
        "７": "7",
        "８": "8",
        "９": "9",
        "．": ".",
        "＋": "+",
        "－": "-",
        "—": "-",
        "–": "-",
        "＊": "*",
        "×": "*",
        "x": "*",
        "X": "*",
        "／": "/",
        "÷": "/",
        "（": "(",
        "）": ")",
    }
)


def evaluate_amount_expression(expr: str) -> tuple[float, str, bool]:
    """Safely evaluate a basic arithmetic expression (+, -, *, /, parentheses).

    Returns ``(computed_value, display_expr, has_binary_op)``.
    Raises ``ValueError`` if the expression is empty, unsafe, or invalid.
    """
    raw = str(expr or "").strip()
    if not raw:
        raise ValueError("empty arithmetic expression")
    if len(raw) > 120:
        raise ValueError("arithmetic expression too long")

    norm = raw.translate(_AMOUNT_EXPR_TRANS)
    norm = re.sub(r"(?<=\d),(?=\d{3}\b)", "", norm)
    norm = re.sub(r"\s+", "", norm)
    if not norm:
        raise ValueError("empty arithmetic expression")

    try:
        tree = ast.parse(norm, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"invalid arithmetic expression: {expr}") from exc

    node_count = 0
    has_binop = False

    def _eval(node: ast.AST) -> float:
        nonlocal node_count, has_binop
        node_count += 1
        if node_count > 60:
            raise ValueError("arithmetic expression too complex")
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ValueError(f"invalid literal in arithmetic expression: {expr}")
            return float(node.value)
        if isinstance(node, ast.UnaryOp):
            operand = _eval(node.operand)
            if isinstance(node.op, ast.UAdd):
                return operand
            if isinstance(node.op, ast.USub):
                return -operand
            raise ValueError(f"unsupported unary operator in expression: {expr}")
        if isinstance(node, ast.BinOp):
            has_binop = True
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                if right == 0:
                    raise ValueError("division by zero in arithmetic expression")
                return left / right
            raise ValueError(f"unsupported operator in expression: {expr}")
        raise ValueError(f"unsupported syntax in arithmetic expression: {expr}")

    val = _eval(tree)
    if not math.isfinite(val):
        raise ValueError(f"non-finite result in arithmetic expression: {expr}")

    rounded = round(val, 2)
    if abs(rounded - round(rounded)) < 1e-9:
        rounded = float(round(rounded))

    display_expr = norm.replace("*", "×").replace("/", "÷")
    return rounded, display_expr, has_binop


def _merge_expression_into_detail(detail: str, display_expr: str) -> str:
    clean_detail = (detail or "").strip()
    clean_expr = (display_expr or "").strip()
    if not clean_expr:
        return clean_detail
    if not clean_detail:
        return clean_expr
    norm_detail = (
        re.sub(r"\s+", "", clean_detail)
        .translate(_AMOUNT_EXPR_TRANS)
        .replace("*", "×")
        .replace("/", "÷")
    )
    if clean_expr in norm_detail:
        return clean_detail
    return f"{clean_detail} {clean_expr}"


def _build_entries_for_ingest(
    payload: Any,
    *,
    user_id: str,
    now: datetime | None = None,
) -> list[BookkeepingEntry]:
    if isinstance(payload, list):
        raw_entries = payload
    elif isinstance(payload, dict):
        raw_entries = payload.get("entries")
        if raw_entries is None and "品項" in payload:
            raw_entries = [payload]
    else:
        raise ValueError("entries payload must be a JSON array or an object with 'entries'")

    if not isinstance(raw_entries, list) or not raw_entries:
        raise ValueError("empty entries")

    tz = ZoneInfo("Asia/Taipei")
    current_dt = now or datetime.now(tz)
    today_str = current_dt.strftime("%Y-%m-%d")

    lock_service = LockService(user_id) if user_id else None
    project_lock = lock_service.get_project_lock() if lock_service else None
    payment_lock = lock_service.get_payment_lock() if lock_service else None
    currency_lock = lock_service.get_currency_lock() if lock_service else None

    canonical_methods = set(_get_canonical_methods())
    ex_service = ExchangeRateService(KVStore())

    entries: list[BookkeepingEntry] = []
    for idx, raw in enumerate(raw_entries, start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"entry[{idx}] must be an object")

        item_name = str(raw.get("品項") or raw.get("item") or "").strip()
        if not item_name:
            raise ValueError(f"entry[{idx}] missing 品項")

        raw_expr = str(raw.get("金額算式") or raw.get("算式") or raw.get("amount_expr") or "").strip()
        raw_amount = raw.get("原幣金額")
        if raw_amount is None:
            raw_amount = raw.get("金額")

        if not raw_expr and isinstance(raw_amount, str):
            cand = raw_amount.strip()
            if any(op in cand for op in ("+", "-", "*", "/", "×", "÷", "x", "X", "＋", "－", "＊", "／", "(")):
                # Only treat as expression if it fails plain float conversion
                try:
                    float(cand)
                except ValueError:
                    raw_expr = cand

        expr_display = ""
        if raw_expr:
            try:
                calc_amount, display_expr, has_binop = evaluate_amount_expression(raw_expr)
            except ValueError as exc:
                raise ValueError(f"entry[{idx}] invalid 金額算式: {raw_expr} ({exc})") from exc
            amount = calc_amount
            if has_binop:
                expr_display = display_expr
        else:
            if raw_amount is None:
                raise ValueError(f"entry[{idx}] missing 原幣金額")
            try:
                amount = float(raw_amount)
            except Exception as exc:
                raise ValueError(f"entry[{idx}] invalid 原幣金額: {raw_amount}") from exc
        if amount == 0:
            raise ValueError(f"entry[{idx}] 原幣金額 cannot be 0")

        explicit_date = bool(str(raw.get("日期") or "").strip())
        date_str = _normalize_date_str(raw.get("日期"), today_str=today_str)
        time_str = _normalize_time_str(raw.get("時間"))

        tx_type = str(raw.get("交易類型") or "支出").strip() or "支出"
        if tx_type not in _ALLOWED_TX_TYPES:
            raise ValueError(f"entry[{idx}] invalid 交易類型: {tx_type}")
        is_cashflow = tx_type in ("轉帳", "提款")

        raw_currency = str(raw.get("原幣別") or raw.get("幣別") or "").strip()
        if not raw_currency:
            currency = currency_lock if (not is_cashflow and currency_lock) else "TWD"
        else:
            norm_cur = ex_service.normalize_currency(raw_currency)
            currency = norm_cur or raw_currency.upper()
        if currency not in ex_service.SUPPORTED_CURRENCIES:
            raise ValueError(f"entry[{idx}] unsupported currency: {currency}")

        raw_fx = raw.get("匯率")
        if currency == "TWD":
            fx_rate = 1.0
        elif raw_fx is not None and str(raw_fx).strip() != "":
            fx_rate = float(raw_fx)
            if fx_rate <= 0:
                raise ValueError(f"entry[{idx}] invalid 匯率: {raw_fx}")
        else:
            fetched = ex_service.get_rate(currency)
            if fetched is None:
                raise ValueError(f"entry[{idx}] exchange rate unavailable for {currency}")
            fx_rate = float(fetched)

        raw_cat = str(raw.get("分類") or "").strip()
        if not raw_cat or raw_cat in _NEEDS_LLM_CATEGORIES:
            raise ValueError(f"entry[{idx}] missing 分類")
        category = resolve_category_input(raw_cat, original_category=None)

        raw_payment = str(raw.get("付款方式") or "").strip()
        if not raw_payment or raw_payment.upper() == "N/A":
            payment = payment_lock if (not is_cashflow and payment_lock) else "N/A"
        else:
            payment = normalize_payment_method(raw_payment)
            if canonical_methods and payment not in canonical_methods:
                raise ValueError(
                    f"entry[{idx}] invalid 付款方式: {raw_payment} (allowed: {', '.join(sorted(canonical_methods))})"
                )

        raw_project = str(raw.get("專案") or "").strip()
        if not raw_project:
            project = project_lock or "日常"
        else:
            project = raw_project

        advance_status = str(raw.get("代墊狀態") or "無").strip() or "無"
        if advance_status not in _ALLOWED_ADVANCE_STATUS:
            raise ValueError(f"entry[{idx}] invalid 代墊狀態: {advance_status}")

        counterparty = str(raw.get("收款支付對象") or raw.get("收款／支付對象") or raw.get("對象") or "").strip()

        raw_necessity = raw.get("必要性")
        if tx_type == "支出":
            if not is_allowed_necessity(raw_necessity):
                raise ValueError(
                    f"entry[{idx}] missing or invalid 必要性 (must be one of: 必要日常支出, 想吃想買但合理, 療癒性支出, 衝動購物（提醒）)"
                )
            necessity = normalize_necessity(raw_necessity, tx_type="支出")
        else:
            necessity = normalize_necessity(raw_necessity, tx_type=tx_type, is_cashflow=is_cashflow)

        detail_note = _merge_expression_into_detail(str(raw.get("明細說明") or "").strip(), expr_display)

        entry = BookkeepingEntry(
            intent="bookkeeping",
            日期=date_str,
            時間=time_str,
            品項=item_name,
            原幣別=currency,
            原幣金額=amount,
            匯率=fx_rate,
            付款方式=payment,
            交易ID=str(raw.get("交易ID") or "").strip(),
            明細說明=detail_note,
            分類=category,
            交易類型=tx_type,
            專案=project,
            必要性=necessity,
            代墊狀態=advance_status,
            收款支付對象=counterparty,
            附註=str(raw.get("附註") or "").strip(),
        )
        # Only treat non-today dates as backdated (which fall back to 23:59 / meal hint).
        # Today's transactions without an explicit time should always use current Taipei time.
        setattr(entry, "_is_backdated", bool(explicit_date and date_str != today_str))
        entries.append(entry)

    # Assign transaction IDs for any entries that did not explicitly specify one.
    missing_id_entries = [e for e in entries if not e.交易ID]
    if missing_id_entries:
        first = missing_id_entries[0]
        use_current_time = not bool(getattr(first, "_is_backdated", False))
        batch_id = build_batch_id(
            first.日期,
            first.時間,
            item=first.品項,
            use_current_time=use_current_time,
        )
        assign_transaction_ids(missing_id_entries, batch_id)

    for e in entries:
        if hasattr(e, "_is_backdated"):
            delattr(e, "_is_backdated")

    return entries


def cmd_ingest(args: argparse.Namespace) -> int:
    """Single-step structured bookkeeping write for natural-language LLM extraction."""
    user_id = args.user_id
    dry_run = bool(args.dry_run)

    try:
        payload = _read_json_arg(
            getattr(args, "entries_json", None),
            use_stdin=bool(getattr(args, "entries_stdin", False)),
        )
    except Exception as e:
        _print_json({"status": "error", "error": {"message": f"invalid entries json: {e}", "reason": "bad_json"}})
        return 1

    try:
        entries = _build_entries_for_ingest(payload, user_id=user_id)
    except ValueError as e:
        _print_json({"status": "error", "error": {"message": str(e), "reason": "validation_error"}})
        return 1
    except Exception as e:
        _print_json({"status": "error", "error": {"message": str(e), "reason": "unexpected"}})
        return 1

    if dry_run:
        transaction_ids = [e.交易ID for e in entries if e.交易ID]
        _print_json(
            {
                "status": "dry_run",
                "result": {
                    "count": len(entries),
                    "transaction_ids": transaction_ids,
                    "entries": [_entry_to_dict(e) for e in entries],
                },
            }
        )
        return 0

    ok = True
    if len(entries) == 1:
        ok = send_to_webhook(entries[0], user_id=user_id)
    else:
        _success, failure = send_multiple_webhooks(entries, user_id=user_id)
        ok = failure == 0

    transaction_ids = [e.交易ID for e in entries if e.交易ID]
    if ok and user_id and transaction_ids:
        KVStore().set(
            _ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id),
            {"transaction_ids": transaction_ids},
            ttl=1800,
        )
    if ok:
        _best_effort_sync_local_cache(entries)

    _print_json(
        {
            "status": "created" if ok else "failed",
            "result": {
                "count": len(entries),
                "transaction_ids": transaction_ids,
                "entries": [
                    {
                        "日期": e.日期,
                        "品項": e.品項,
                        "原幣別": e.原幣別,
                        "金額": e.原幣金額,
                        "匯率": e.匯率,
                        "付款方式": e.付款方式,
                        "分類": e.分類,
                        "必要性": e.必要性,
                        "專案": e.專案,
                        "交易類型": e.交易類型,
                        "交易ID": e.交易ID,
                    }
                    for e in entries
                ],
            },
        }
    )
    return 0 if ok else 1


def _lock_snapshot(lock_service: LockService) -> dict[str, Any]:
    return {
        "payment": lock_service.get_payment_lock(),
        "project": lock_service.get_project_lock(),
        "currency": lock_service.get_currency_lock(),
        "reconcile": lock_service.get_reconcile_lock(),
    }


def cmd_lock_status(args: argparse.Namespace) -> int:
    lock_service = LockService(args.user_id)
    _print_json({"status": "ok", "result": _lock_snapshot(lock_service)})
    return 0


def cmd_lock_set(args: argparse.Namespace) -> int:
    lock_service = LockService(args.user_id)
    updated: list[str] = []

    if args.payment:
        norm_pay = normalize_payment_method(args.payment)
        canonical = set(_get_canonical_methods())
        if canonical and norm_pay not in canonical:
            _print_json(
                {
                    "status": "error",
                    "error": {
                        "message": f"invalid payment method: {args.payment}",
                        "reason": "invalid_payment_method",
                        "allowed": sorted(canonical),
                    },
                }
            )
            return 1
        lock_service.set_payment_lock(norm_pay)
        updated.append("payment")

    if args.project:
        resolved, err = lock_service.resolve_project_name(args.project)
        if not resolved:
            _print_json(
                {
                    "status": "error",
                    "error": {"message": err or f"invalid project: {args.project}", "reason": "invalid_project"},
                }
            )
            return 1
        lock_service.set_project_lock(resolved)
        updated.append("project")

    if args.currency:
        lock_service.set_currency_lock(args.currency)
        updated.append("currency")

    if not updated:
        _print_json(
            {
                "status": "error",
                "error": {"message": "specify at least one of --payment, --project, --currency", "reason": "invalid_input"},
            }
        )
        return 1

    _print_json({"status": "ok", "updated": updated, "result": _lock_snapshot(lock_service)})
    return 0


def cmd_lock_clear(args: argparse.Namespace) -> int:
    lock_service = LockService(args.user_id)
    cleared: list[str] = []

    if args.all or (not args.payment and not args.project and not args.currency):
        lock_service.remove_all_locks()
        cleared = ["payment", "project", "currency", "reconcile"]
    else:
        if args.payment:
            lock_service.remove_payment_lock()
            cleared.append("payment")
        if args.project:
            lock_service.remove_project_lock()
            cleared.append("project")
        if args.currency:
            lock_service.remove_currency_lock()
            cleared.append("currency")

    _print_json({"status": "ok", "cleared": cleared, "result": _lock_snapshot(lock_service)})
    return 0


def cmd_undo(args: argparse.Namespace) -> int:
    user_id = args.user_id

    kv = KVStore()
    cached = kv.get(_ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id))
    transaction_ids = []
    if isinstance(cached, dict):
        transaction_ids = cached.get("transaction_ids") or []

    if not transaction_ids:
        _print_json({"status": "error", "error": {"message": "no last created transaction", "reason": "empty"}})
        return 1

    notion = NotionService()
    archived: list[str] = []
    failed: list[str] = []
    for tid in transaction_ids:
        if notion.archive_by_transaction_id(str(tid), ignore_missing=True):
            archived.append(str(tid))
        else:
            failed.append(str(tid))

    # Clear last-created key best-effort to avoid repeated undo attempts.
    try:
        kv.set(_ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id), {"transaction_ids": []}, ttl=60)
    except Exception:
        pass
    if archived:
        try:
            from app.services.local_ledger import delete_by_transaction_ids_if_exists

            delete_by_transaction_ids_if_exists(archived)
        except Exception:
            pass

    _print_json({"status": "ok" if not failed else "partial", "result": {"archived": archived, "failed": failed}})
    return 0 if not failed else 1


def _normalize_bank_name(value: str) -> str:
    raw = (value or "").strip()
    if raw in ("台新", "Taishin", "taishin"):
        return "台新"
    if raw in ("華南", "華南銀行", "huanan", "Huanan", "HUANAN"):
        return "華南"
    if raw in ("富邦", "台北富邦", "Fubon", "fubon"):
        return "富邦"
    if raw in ("永豐", "永豐銀行", "SinoPac", "sinopac", "SINOPAC"):
        return "永豐"
    if raw in ("聯邦", "聯邦銀行", "Union", "UNION", "union"):
        return "聯邦"
    if raw in ("星展", "星展銀行", "DBS", "dbs", "Dbs"):
        return "星展"
    return raw


def _bank_supported(bank: str) -> bool:
    return get_bank_config(bank) is not None


def _statement_lines_from_json_payload(raw: str) -> list[TaishinStatementLine]:
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError("lines_json must be a JSON array")

    lines: list[TaishinStatementLine] = []
    for idx, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"line[{idx}] must be an object")

        desc = (item.get("description") or "").strip()
        if not desc:
            raise ValueError(f"line[{idx}] missing description")

        try:
            twd_amount = float(item.get("twd_amount"))
        except Exception as e:  # pragma: no cover - defensive parse error branch
            raise ValueError(f"line[{idx}] invalid twd_amount") from e

        lines.append(
            TaishinStatementLine(
                card_hint=item.get("card_hint"),
                trans_date=item.get("trans_date"),
                post_date=item.get("post_date"),
                description=desc,
                twd_amount=twd_amount,
                fx_date=item.get("fx_date"),
                country=item.get("country"),
                currency=item.get("currency"),
                foreign_amount=(float(item["foreign_amount"]) if item.get("foreign_amount") is not None else None),
                is_fee=bool(item.get("is_fee")),
                fee_reference_amount=(
                    float(item["fee_reference_amount"]) if item.get("fee_reference_amount") is not None else None
                ),
            )
        )

    if not lines:
        raise ValueError("lines_json is empty")

    return lines


def _normalize_statement_line_payment_methods(
    lines: list[TaishinStatementLine],
    *,
    allowed_payment_methods: list[str],
    card_aliases: dict[str, str] | None = None,
) -> list[TaishinStatementLine]:
    if not lines:
        return lines
    aliases = {
        str(k).strip(): str(v).strip()
        for k, v in (card_aliases or {}).items()
        if str(k).strip() and str(v).strip()
    }

    def _mapped_hint(raw_hint: str | None) -> str | None:
        if raw_hint is None:
            return None
        h = str(raw_hint).strip()
        if not h:
            return None
        return aliases.get(h, h)

    allowed = [m for m in (allowed_payment_methods or []) if isinstance(m, str) and m.strip()]
    if not allowed:
        return [
            TaishinStatementLine(
                card_hint=_mapped_hint(ln.card_hint),
                trans_date=ln.trans_date,
                post_date=ln.post_date,
                description=ln.description,
                twd_amount=ln.twd_amount,
                fx_date=ln.fx_date,
                country=ln.country,
                currency=ln.currency,
                foreign_amount=ln.foreign_amount,
                is_fee=ln.is_fee,
                fee_reference_amount=ln.fee_reference_amount,
            )
            for ln in lines
        ]

    # When reconcile lock has exactly one payment method, force all imported lines
    # to that method if model output is missing/noisy (e.g. last-4 digits like 8905).
    if len(allowed) == 1:
        target = allowed[0]
        return [
            TaishinStatementLine(
                card_hint=(mh if mh in allowed else target),
                trans_date=ln.trans_date,
                post_date=ln.post_date,
                description=ln.description,
                twd_amount=ln.twd_amount,
                fx_date=ln.fx_date,
                country=ln.country,
                currency=ln.currency,
                foreign_amount=ln.foreign_amount,
                is_fee=ln.is_fee,
                fee_reference_amount=ln.fee_reference_amount,
            )
            for ln in lines
            for mh in [_mapped_hint(ln.card_hint)]
        ]

    return [
        TaishinStatementLine(
            card_hint=(mh if mh in allowed else None),
            trans_date=ln.trans_date,
            post_date=ln.post_date,
            description=ln.description,
            twd_amount=ln.twd_amount,
            fx_date=ln.fx_date,
            country=ln.country,
            currency=ln.currency,
            foreign_amount=ln.foreign_amount,
            is_fee=ln.is_fee,
            fee_reference_amount=ln.fee_reference_amount,
        )
        for ln in lines
        for mh in [_mapped_hint(ln.card_hint)]
    ]


def _backfill_missing_statement_dates(lines: list[TaishinStatementLine]) -> list[TaishinStatementLine]:
    out: list[TaishinStatementLine] = []
    for ln in (lines or []):
        trans = (ln.trans_date or "").strip() or None
        post = (ln.post_date or "").strip() or None
        if trans and not post:
            post = trans
        if post and not trans:
            trans = post
        out.append(
            TaishinStatementLine(
                card_hint=ln.card_hint,
                trans_date=trans,
                post_date=post,
                description=ln.description,
                twd_amount=ln.twd_amount,
                fx_date=ln.fx_date,
                country=ln.country,
                currency=ln.currency,
                foreign_amount=ln.foreign_amount,
                is_fee=ln.is_fee,
                fee_reference_amount=ln.fee_reference_amount,
            )
        )
    return out


def _drop_statement_lines_without_dates(lines: list[TaishinStatementLine]) -> tuple[list[TaishinStatementLine], int]:
    kept: list[TaishinStatementLine] = []
    dropped = 0
    for ln in (lines or []):
        trans = (ln.trans_date or "").strip()
        post = (ln.post_date or "").strip()
        if not trans and not post:
            dropped += 1
            continue
        kept.append(ln)
    return kept, dropped


def _extract_amount_from_desc_yuan(desc: str) -> float | None:
    values = re.findall(r"([0-9][0-9,]*)\s*元", desc or "")
    if not values:
        return None
    try:
        return float(values[-1].replace(",", ""))
    except Exception:
        return None


def _execute_bk_text(
    *,
    user_id: str,
    text: str,
    tx_date: str | None = None,
    single_suffix: int | None = None,
) -> tuple[bool, list[str], str | None]:
    result = process_with_parser(text, skip_gpt=True, user_id=user_id)
    if result.intent == "error":
        return False, [], result.error_message

    entries = list(result.entries or [])
    if not entries:
        return False, [], "no_entries"
    if any(_is_needs_llm_entry(e) for e in entries):
        return False, [], "needs_llm"
    if tx_date:
        for e in entries:
            e.日期 = tx_date
        batch_id = build_batch_id(tx_date, item=(entries[0].品項 if entries else None), use_current_time=False)
        assign_transaction_ids(entries, batch_id)
        if len(entries) == 1 and single_suffix is not None:
            entries[0].交易ID = f"{batch_id}-{int(single_suffix):02d}"

    ok = True
    if len(entries) == 1:
        ok = send_to_webhook(entries[0], user_id=user_id)
    else:
        _success, failure = send_multiple_webhooks(entries, user_id=user_id)
        ok = failure == 0

    transaction_ids = [e.交易ID for e in entries if e.交易ID]
    return ok, transaction_ids, (None if ok else "webhook_failed")


def _apply_sinopac_autobookkeeping(
    *,
    user_id: str,
    statement_id: str,
    statement_month: str,
    lines: list[TaishinStatementLine],
    line_page_ids: list[str],
    statement_page_id: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    kv = KVStore()
    created = 0
    skipped = 0
    failed: list[dict[str, str]] = []

    for idx, ln in enumerate(lines):
        if idx >= len(line_page_ids):
            break
        line_id = line_page_ids[idx]
        desc = (ln.description or "").strip()
        if not desc:
            continue

        rule = None
        text = None
        if "大戶消費回饋入帳戶" in desc:
            amt = _extract_amount_from_desc_yuan(desc)
            if amt is None or amt <= 0:
                skipped += 1
                continue
            rule = "rebate_income"
            text = f"收入 {int(amt) if float(amt).is_integer() else amt} 回饋金 大戶網銀"
        elif "永豐自扣已入帳" in desc:
            amt = abs(float(ln.twd_amount or 0))
            if amt <= 0:
                skipped += 1
                continue
            rule = "autodebit_card_payment"
            text = f"大戶網銀繳卡費到大戶信用卡 {int(amt) if float(amt).is_integer() else amt}"
        else:
            continue

        dedupe_key = _CC_AUTO_POST_KEY.format(statement_id=statement_id, line_id=line_id, rule=rule)
        if (not force) and kv.get(dedupe_key):
            skipped += 1
            continue

        tx_date = _normalize_statement_date(statement_month, ln.trans_date) if ln.trans_date else None
        ok, tx_ids, err = _execute_bk_text(
            user_id=user_id,
            text=str(text),
            tx_date=tx_date,
            single_suffix=idx + 1,
        )
        if not ok:
            failed.append({"line_id": line_id, "rule": str(rule), "error": str(err or "unknown")})
            continue

        ledger_page_ids = _fetch_ledger_page_ids_by_transaction_ids(tx_ids)
        if ledger_page_ids and statement_page_id:
            _link_statement_line_to_ledger(
                line_page_id=line_id,
                ledger_page_ids=ledger_page_ids,
                statement_page_id=statement_page_id,
            )

        kv.set(
            dedupe_key,
            {
                "line_id": line_id,
                "rule": rule,
                "transaction_ids": tx_ids,
                "ledger_page_ids": ledger_page_ids,
            },
            ttl=86400 * 30,
        )
        created += 1

    return {"created": created, "skipped": skipped, "failed": failed}


def _relation_ids(prop: dict[str, Any]) -> list[str]:
    rel = (prop or {}).get("relation") or []
    out: list[str] = []
    for r in rel:
        if isinstance(r, dict):
            pid = r.get("id")
            if pid:
                out.append(str(pid))
    return out


def _merge_relation_ids(prop: dict[str, Any], add_ids: list[str]) -> list[str]:
    merged = sorted(set(_relation_ids(prop) + [x for x in add_ids if x]))
    return merged


def _fetch_ledger_page_ids_by_transaction_ids(transaction_ids: list[str]) -> list[str]:
    if not NOTION_DATABASE_ID:
        return []
    out: list[str] = []
    for tid in transaction_ids:
        if not tid:
            continue
        data = _notion_query(
            NOTION_DATABASE_ID,
            {"page_size": 20, "filter": {"property": "交易ID", "rich_text": {"equals": tid}}},
        )
        for r in data.get("results") or []:
            pid = r.get("id")
            if pid:
                out.append(str(pid))
    return sorted(set(out))


def _link_statement_line_to_ledger(*, line_page_id: str, ledger_page_ids: list[str], statement_page_id: str) -> None:
    if not line_page_id or not ledger_page_ids:
        return

    line_page = _notion_get_page(line_page_id)
    lprops = (line_page or {}).get("properties") or {}
    line_target_rel = _merge_relation_ids(lprops.get("對應帳目") or {}, ledger_page_ids)
    patch_line: dict[str, Any] = {
        "對帳狀態": {"select": {"name": "matched"}},
        "對應帳目": {"relation": [{"id": x} for x in line_target_rel]},
    }
    if statement_page_id:
        patch_line["所屬帳單"] = {"relation": [{"id": statement_page_id}]}
    _notion_patch_page(line_page_id, patch_line)

    for ledger_id in ledger_page_ids:
        led_page = _notion_get_page(ledger_id)
        props = (led_page or {}).get("properties") or {}
        line_rel = _merge_relation_ids(props.get("對應帳單明細") or {}, [line_page_id])
        stmt_rel = _merge_relation_ids(props.get("對應帳單") or {}, [statement_page_id])
        _notion_patch_page(
            ledger_id,
            {
                "對應帳單明細": {"relation": [{"id": x} for x in line_rel]},
                "對應帳單": {"relation": [{"id": x} for x in stmt_rel]},
            },
        )


def _date_start(prop: dict[str, Any]) -> str | None:
    d = (prop or {}).get("date")
    if not isinstance(d, dict):
        return None
    v = d.get("start")
    if not isinstance(v, str) or not v.strip():
        return None
    return v[:10]


def _number_value(prop: dict[str, Any]) -> float | None:
    n = (prop or {}).get("number")
    try:
        return float(n) if n is not None else None
    except Exception:
        return None


def _select_name(prop: dict[str, Any]) -> str | None:
    s = (prop or {}).get("select")
    if not isinstance(s, dict):
        return None
    name = s.get("name")
    return str(name).strip() if name else None


def _rt_plain(prop: dict[str, Any]) -> str:
    rt = (prop or {}).get("rich_text") or []
    if not rt or not isinstance(rt, list):
        return ""
    t0 = rt[0] if isinstance(rt[0], dict) else {}
    plain = t0.get("plain_text")
    if isinstance(plain, str) and plain.strip():
        return plain.strip()
    txt = t0.get("text")
    if isinstance(txt, dict):
        c = txt.get("content")
        if isinstance(c, str):
            return c.strip()
    return ""


def _title_plain(prop: dict[str, Any]) -> str:
    arr = (prop or {}).get("title") or []
    if not arr or not isinstance(arr, list):
        return ""
    t0 = arr[0] if isinstance(arr[0], dict) else {}
    plain = t0.get("plain_text")
    if isinstance(plain, str) and plain.strip():
        return plain.strip()
    txt = t0.get("text")
    if isinstance(txt, dict):
        c = txt.get("content")
        if isinstance(c, str):
            return c.strip()
    return ""


def _fetch_statement_lines_for_autobookkeeping(statement_id: str) -> tuple[list[TaishinStatementLine], list[str]]:
    if not NOTION_CC_STATEMENT_LINES_DB_ID:
        raise RuntimeError("NOTION_CC_STATEMENT_LINES_DB_ID not configured")

    rows: list[dict[str, Any]] = []
    cursor = None
    while True:
        payload: dict[str, Any] = {
            "page_size": 100,
            "filter": {"property": "帳單ID", "rich_text": {"equals": statement_id}},
        }
        if cursor:
            payload["start_cursor"] = cursor
        data = _notion_query(NOTION_CC_STATEMENT_LINES_DB_ID, payload)
        rows.extend(data.get("results") or [])
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")

    lines: list[TaishinStatementLine] = []
    line_ids: list[str] = []
    for row in rows:
        pid = row.get("id")
        props = row.get("properties") or {}
        if not pid or not isinstance(props, dict):
            continue
        desc = _rt_plain(props.get("消費明細") or {}) or _title_plain(props.get("Name") or {})
        twd = _number_value(props.get("新臺幣金額") or {}) or 0.0
        trans = _date_start(props.get("消費日") or {})
        post = _date_start(props.get("入帳起息日") or {})
        fx = _date_start(props.get("外幣折算日") or {})
        country = _select_name(props.get("消費地") or {})
        currency = _select_name(props.get("幣別") or {}) or "TWD"
        foreign_amount = _number_value(props.get("外幣金額") or {})
        is_fee = bool((props.get("是否手續費") or {}).get("checkbox") is True)
        fee_ref = _number_value(props.get("手續費參考金額") or {})

        lines.append(
            TaishinStatementLine(
                card_hint=_select_name(props.get("付款方式") or {}),
                trans_date=trans,
                post_date=post,
                description=desc,
                twd_amount=twd,
                fx_date=fx,
                country=country,
                currency=currency,
                foreign_amount=foreign_amount,
                is_fee=is_fee,
                fee_reference_amount=fee_ref,
            )
        )
        line_ids.append(str(pid))
    return lines, line_ids


def cmd_cc_lock(args: argparse.Namespace) -> int:
    user_id = args.user_id
    bank = _normalize_bank_name(args.bank)
    period = args.period

    if not _bank_supported(bank):
        _print_json(
            {
                "status": "error",
                "error": {
                    "message": "unsupported bank",
                    "reason": "unsupported_bank",
                    "supported_banks": ["台新", "華南", "富邦", "永豐", "聯邦", "星展"],
                },
            }
        )
        return 1

    LockService(user_id).set_reconcile_lock(bank=bank, period=period)
    lock_val = LockService(user_id).get_reconcile_lock() or {}
    _print_json({"status": "ok", "result": lock_val})
    return 0


def cmd_cc_status(args: argparse.Namespace) -> int:
    user_id = args.user_id
    lock_val = LockService(user_id).get_reconcile_lock()
    _print_json({"status": "ok", "result": lock_val or {}})
    return 0


def cmd_cc_unlock(args: argparse.Namespace) -> int:
    user_id = args.user_id
    LockService(user_id).remove_reconcile_lock()
    _print_json({"status": "ok"})
    return 0


def cmd_cc_set_card_alias(args: argparse.Namespace) -> int:
    user_id = args.user_id
    bank = _normalize_bank_name(args.bank)
    last4 = (args.last4 or "").strip()
    payment_method = (args.payment_method or "").strip()
    if not bank or not last4 or not payment_method:
        _print_json(
            {
                "status": "error",
                "error": {"message": "bank, last4, payment_method are required", "reason": "invalid_input"},
            }
        )
        return 1

    try:
        lock_service = LockService(user_id)
        lock_service.set_card_alias(bank=bank, last4=last4, payment_method=payment_method)
        _print_json(
            {
                "status": "ok",
                "result": {"bank": bank, "last4": last4, "payment_method": payment_method, "aliases": lock_service.get_card_aliases(bank)},
            }
        )
        return 0
    except ValueError as e:
        _print_json({"status": "error", "error": {"message": str(e), "reason": "invalid_input"}})
        return 1
    except Exception as e:
        _print_json({"status": "error", "error": {"message": str(e), "reason": "unexpected"}})
        return 1


def cmd_cc_list_card_alias(args: argparse.Namespace) -> int:
    user_id = args.user_id
    bank = _normalize_bank_name(args.bank)
    aliases = LockService(user_id).get_card_aliases(bank)
    _print_json({"status": "ok", "result": {"bank": bank, "aliases": aliases}})
    return 0


def cmd_cc_del_card_alias(args: argparse.Namespace) -> int:
    user_id = args.user_id
    bank = _normalize_bank_name(args.bank)
    last4 = (args.last4 or "").strip()
    if not bank or not last4:
        _print_json({"status": "error", "error": {"message": "bank and last4 are required", "reason": "invalid_input"}})
        return 1
    lock_service = LockService(user_id)
    lock_service.remove_card_alias(bank=bank, last4=last4)
    _print_json({"status": "ok", "result": {"bank": bank, "last4": last4, "aliases": lock_service.get_card_aliases(bank)}})
    return 0


def cmd_cc_import(args: argparse.Namespace) -> int:
    user_id = args.user_id
    image_path = args.image_path
    message_id = args.message_id
    no_llm = bool(args.no_llm)
    lines_json = args.lines_json
    lines_json_path = args.lines_json_path

    lock_service = LockService(user_id)
    lock_val = lock_service.get_reconcile_lock() or {}
    bank = _normalize_bank_name(lock_val.get("bank") or "")
    period = lock_val.get("period")
    statement_id = lock_val.get("statement_id")
    methods = lock_val.get("payment_methods") or []

    if not period or not statement_id or not _bank_supported(bank):
        _print_json({"status": "error", "error": {"message": "reconcile lock not set", "reason": "missing_lock"}})
        return 1

    try:
        lines: list[TaishinStatementLine]
        image_data: bytes | None = None

        if lines_json or lines_json_path:
            if lines_json and lines_json_path:
                _print_json(
                    {
                        "status": "error",
                        "error": {"message": "provide only one of lines-json and lines-json-path", "reason": "invalid_input"},
                    }
                )
                return 1
            raw = lines_json
            if lines_json_path:
                raw = Path(str(lines_json_path)).read_text(encoding="utf-8")
            lines = _statement_lines_from_json_payload(str(raw or ""))
        elif image_path:
            if no_llm:
                _print_json(
                    {
                        "status": "error",
                        "error": {
                            "message": "no_llm mode requires lines-json or lines-json-path",
                            "reason": "missing_structured_lines",
                        },
                    }
                )
                return 1

            with open(image_path, "rb") as f:
                image_data = f.read()

            if bank == "台新":
                lines = extract_taishin_statement_lines(image_data, statement_month=period)
            elif bank == "華南":
                lines = extract_huanan_statement_lines(image_data, statement_month=period)
            elif bank == "富邦":
                lines = extract_fubon_statement_lines(image_data, statement_month=period)
            elif bank == "永豐":
                lines = extract_sinopac_statement_lines(image_data, statement_month=period)
            elif bank == "聯邦":
                lines = extract_union_statement_lines(image_data, statement_month=period)
            else:
                _print_json({"status": "error", "error": {"message": "unsupported bank", "reason": "unsupported_bank"}})
                return 1
        else:
            _print_json(
                {
                    "status": "error",
                    "error": {
                        "message": "missing input: provide image-path or structured lines",
                        "reason": "missing_input",
                    },
                }
            )
            return 1

        lines, dropped_no_date_count = _drop_statement_lines_without_dates(lines)
        lines = _backfill_missing_statement_dates(lines)
        if not lines:
            _print_json(
                {
                    "status": "error",
                    "error": {
                        "message": "no statement lines with valid date",
                        "reason": "missing_statement_date",
                    },
                }
            )
            return 1
        card_aliases = lock_service.get_card_aliases(bank)
        lines = _normalize_statement_line_payment_methods(
            lines,
            allowed_payment_methods=list(methods),
            card_aliases=card_aliases,
        )

        statement_page_id = ensure_cc_statement_page(
            statement_id=statement_id,
            period=period,
            bank=bank,
            source_note=(
                f"assistant_cli image_path={image_path}" + (f" message_id={message_id}" if message_id else "")
                if image_path
                else "assistant_cli lines_json import"
            ),
        )

        # OCR preview for audit (Taishin parser only)
        if bank == "台新" and image_data is not None:
            try:
                ocr_text = extract_taishin_statement_text(image_data, enable_compression=False)
                preview = build_ocr_preview(ocr_text)
                append_statement_note(statement_page_id=statement_page_id, note=f"[OCR preview]\n{preview}")
            except Exception:
                pass

        created_ids = notion_create_cc_statement_lines(
            statement_month=period,
            statement_id=statement_id,
            lines=lines,
            statement_page_id=statement_page_id,
        )

        warning = detect_statement_date_anomaly(period, lines)
        auto_bookkeeping = None
        if bank == "永豐":
            auto_bookkeeping = _apply_sinopac_autobookkeeping(
                user_id=user_id,
                statement_id=statement_id,
                statement_month=period,
                lines=lines,
                line_page_ids=created_ids,
                statement_page_id=statement_page_id,
            )

        # increment uploaded count (best-effort)
        try:
            lock_val["uploaded_images"] = int(lock_val.get("uploaded_images", 0)) + 1
            lock_service.kv.set(
                f"lock:reconcile:{user_id}",
                lock_val,
                ttl=86400 * 7,
            )
        except Exception:
            pass

        _print_json(
            {
                "status": "ok",
                "result": {
                    "bank": bank,
                    "period": period,
                    "statement_id": statement_id,
                    "statement_page_id": statement_page_id,
                    "created_count": len(created_ids),
                    "dropped_no_date_count": dropped_no_date_count,
                    "warning": warning,
                    "auto_bookkeeping": auto_bookkeeping,
                },
            }
        )
        return 0

    except StatementVisionError as e:
        _print_json({"status": "error", "error": {"message": str(e), "reason": "vision_error"}})
        return 1
    except Exception as e:
        _print_json({"status": "error", "error": {"message": str(e), "reason": "unexpected"}})
        return 1


def cmd_cc_run(args: argparse.Namespace) -> int:
    user_id = args.user_id

    lock_service = LockService(user_id)
    lock_val = lock_service.get_reconcile_lock() or {}
    bank = _normalize_bank_name(lock_val.get("bank") or "")
    period = lock_val.get("period")
    statement_id = lock_val.get("statement_id")

    if not period or not statement_id or not _bank_supported(bank):
        _print_json({"status": "error", "error": {"message": "reconcile lock not set", "reason": "missing_lock"}})
        return 1

    try:
        payment_methods = lock_val.get("payment_methods") or []
        summary = reconcile_statement(
            statement_id=statement_id,
            period=period,
            payment_methods=payment_methods,
            bank=bank,
        )
        text = format_reconcile_summary(summary)
        _print_json({"status": "ok", "result": summary.__dict__, "summary_text": text})
        return 0
    except Exception as e:
        _print_json({"status": "error", "error": {"message": str(e), "reason": "unexpected"}})
        return 1


def cmd_cc_reapply_auto(args: argparse.Namespace) -> int:
    user_id = args.user_id
    force = bool(getattr(args, "force", False))

    lock_val = LockService(user_id).get_reconcile_lock() or {}
    bank = lock_val.get("bank")
    period = lock_val.get("period")
    statement_id = lock_val.get("statement_id")
    if not period or not statement_id or not _bank_supported(bank):
        _print_json({"status": "error", "error": {"message": "reconcile lock not set", "reason": "missing_lock"}})
        return 1
    if bank != "永豐":
        _print_json({"status": "error", "error": {"message": f"bank not supported: {bank}", "reason": "bank_unsupported"}})
        return 1

    try:
        lines, line_ids = _fetch_statement_lines_for_autobookkeeping(statement_id)
        statement_page_id = ensure_cc_statement_page(statement_id=statement_id, period=period, bank=bank)
        result = _apply_sinopac_autobookkeeping(
            user_id=user_id,
            statement_id=statement_id,
            statement_month=period,
            lines=lines,
            line_page_ids=line_ids,
            statement_page_id=statement_page_id,
            force=force,
        )
        _print_json(
            {
                "status": "ok",
                "result": {
                    "statement_id": statement_id,
                    "period": period,
                    "bank": bank,
                    "line_count": len(lines),
                    "force": force,
                    "auto_bookkeeping": result,
                },
            }
        )
        return 0
    except Exception as e:
        _print_json({"status": "error", "error": {"message": str(e), "reason": "unexpected"}})
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="assistant_cli", description="OpenClaw local assistant CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    bk = sub.add_parser("bk", help="Parse and write bookkeeping entries (rules-first)")
    bk.add_argument("--user-id", required=True)
    bk.add_argument("--text", required=True)
    bk.add_argument("--no-llm", action="store_true", help="Never call OpenAI (deterministic-only)")
    bk.add_argument("--dry-run", action="store_true", help="Do not write to Notion/webhook")
    bk.set_defaults(func=cmd_bk)

    apply = sub.add_parser("apply", help="Apply OpenClaw-inferred fields and write to Notion")
    apply.add_argument("--user-id", required=True)
    apply.add_argument("--draft-json", required=False, help="Draft JSON string (or '-' to read from stdin)")
    apply.add_argument("--draft-stdin", action="store_true", help="Read draft JSON from stdin")
    apply.add_argument("--dry-run", action="store_true", help="Do not write to Notion/webhook")
    apply.set_defaults(func=cmd_apply)

    ingest = sub.add_parser("ingest", help="Single-step structured bookkeeping write (LLM-extracted JSON -> validate -> Notion)")
    ingest.add_argument("--user-id", required=True)
    ingest.add_argument("--entries-json", required=False, help="Entries JSON string (or '-' to read from stdin)")
    ingest.add_argument("--entries-stdin", action="store_true", help="Read entries JSON from stdin")
    ingest.add_argument("--dry-run", action="store_true", help="Validate and normalize without writing to Notion")
    ingest.set_defaults(func=cmd_ingest)

    lock = sub.add_parser("lock", help="Manage per-user session locks (payment/project/currency)")
    lock_sub = lock.add_subparsers(dest="lock_command", required=True)

    lock_status = lock_sub.add_parser("status", help="Show current session locks")
    lock_status.add_argument("--user-id", required=True)
    lock_status.set_defaults(func=cmd_lock_status)

    lock_set = lock_sub.add_parser("set", help="Set payment/project/currency lock")
    lock_set.add_argument("--user-id", required=True)
    lock_set.add_argument("--payment", required=False)
    lock_set.add_argument("--project", required=False)
    lock_set.add_argument("--currency", required=False)
    lock_set.set_defaults(func=cmd_lock_set)

    lock_clear = lock_sub.add_parser("clear", help="Clear one or all session locks")
    lock_clear.add_argument("--user-id", required=True)
    lock_clear.add_argument("--payment", action="store_true")
    lock_clear.add_argument("--project", action="store_true")
    lock_clear.add_argument("--currency", action="store_true")
    lock_clear.add_argument("--all", action="store_true")
    lock_clear.set_defaults(func=cmd_lock_clear)

    undo = sub.add_parser("undo", help="Archive the last created entries for this user")
    undo.add_argument("--user-id", required=True)
    undo.set_defaults(func=cmd_undo)

    cc = sub.add_parser("cc", help="Credit card statement import/reconcile helpers")
    cc_sub = cc.add_subparsers(dest="cc_command", required=True)

    cc_lock = cc_sub.add_parser("lock", help="Lock reconcile mode")
    cc_lock.add_argument("--user-id", required=True)
    cc_lock.add_argument("--bank", required=True)
    cc_lock.add_argument("--period", required=True)
    cc_lock.set_defaults(func=cmd_cc_lock)

    cc_status = cc_sub.add_parser("status", help="Show current reconcile lock")
    cc_status.add_argument("--user-id", required=True)
    cc_status.set_defaults(func=cmd_cc_status)

    cc_unlock = cc_sub.add_parser("unlock", help="Unlock reconcile mode")
    cc_unlock.add_argument("--user-id", required=True)
    cc_unlock.set_defaults(func=cmd_cc_unlock)

    cc_set_card_alias = cc_sub.add_parser("set-card-alias", help="Set per-bank card last4 -> payment method alias")
    cc_set_card_alias.add_argument("--user-id", required=True)
    cc_set_card_alias.add_argument("--bank", required=True)
    cc_set_card_alias.add_argument("--last4", required=True, help="Card last4 or card_hint token")
    cc_set_card_alias.add_argument("--payment-method", required=True)
    cc_set_card_alias.set_defaults(func=cmd_cc_set_card_alias)

    cc_list_card_alias = cc_sub.add_parser("list-card-alias", help="List per-bank card aliases")
    cc_list_card_alias.add_argument("--user-id", required=True)
    cc_list_card_alias.add_argument("--bank", required=True)
    cc_list_card_alias.set_defaults(func=cmd_cc_list_card_alias)

    cc_del_card_alias = cc_sub.add_parser("del-card-alias", help="Delete per-bank card alias by last4")
    cc_del_card_alias.add_argument("--user-id", required=True)
    cc_del_card_alias.add_argument("--bank", required=True)
    cc_del_card_alias.add_argument("--last4", required=True)
    cc_del_card_alias.set_defaults(func=cmd_cc_del_card_alias)

    cc_import = cc_sub.add_parser("import", help="Import statement image for current locked bank")
    cc_import.add_argument("--user-id", required=True)
    cc_import.add_argument("--image-path", required=False)
    cc_import.add_argument("--lines-json", required=False, help="Structured statement lines JSON array")
    cc_import.add_argument("--lines-json-path", required=False, help="Path to structured statement lines JSON file")
    cc_import.add_argument("--no-llm", action="store_true", help="Do not call OpenAI; requires structured lines input")
    cc_import.add_argument("--message-id", required=False)
    cc_import.set_defaults(func=cmd_cc_import)

    cc_run = cc_sub.add_parser("run", help="Run reconcile for current statement")
    cc_run.add_argument("--user-id", required=True)
    cc_run.set_defaults(func=cmd_cc_run)

    cc_reapply_auto = cc_sub.add_parser("reapply-auto", help="Re-run SinoPac auto-bookkeeping without re-importing statement lines")
    cc_reapply_auto.add_argument("--user-id", required=True)
    cc_reapply_auto.add_argument("--force", action="store_true", help="Ignore dedupe key and run again")
    cc_reapply_auto.set_defaults(func=cmd_cc_reapply_auto)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
