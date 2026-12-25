# -*- coding: utf-8 -*-
"""Manage automation rules, reporting scopes, and local-only PDF password store."""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from app.services.local_ledger import REPORTING_CONFIG_PATH, load_reporting_config
from app.shared.private_config import CREDENTIALS_HOME, private_path, readable_path

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
AUTOMATION_RULES_PATH = private_path("automation_rules.yaml")
DEFAULT_PDF_PASSWORD_PATH = Path(
    os.getenv(
        "BOOKKEEPER_PDF_PASSWORDS_PATH",
        str(CREDENTIALS_HOME / "credentials" / "bank-pdf.passwords.json"),
    )
)

ALLOWED_RECURRING_MODES = ("self_transfer", "external_expense")


def _atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)
    if mode is not None:
        os.chmod(path, mode)


def load_automation_config(path: Path | None = None) -> dict[str, Any]:
    cfg_path = path or readable_path("automation_rules.yaml")
    if not cfg_path.exists():
        return {"version": "1.0", "recurring_rules": [], "statement_sources": []}
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        return {"version": "1.0", "recurring_rules": [], "statement_sources": []}
    data.setdefault("version", "1.0")
    data.setdefault("recurring_rules", [])
    data.setdefault("statement_sources", [])
    return data


def save_automation_config(data: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    cfg_path = path or AUTOMATION_RULES_PATH
    dumped = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)
    _atomic_write_text(cfg_path, dumped)
    return data


def list_recurring_rules(path: Path | None = None) -> list[dict[str, Any]]:
    cfg = load_automation_config(path)
    return [dict(r) for r in (cfg.get("recurring_rules") or []) if isinstance(r, dict)]


def list_statement_sources(path: Path | None = None, *, include_disabled: bool = True) -> list[dict[str, Any]]:
    cfg = load_automation_config(path)
    sources = [dict(s) for s in (cfg.get("statement_sources") or []) if isinstance(s, dict)]
    if not include_disabled:
        sources = [s for s in sources if s.get("enabled", True)]
    return sources


def normalize_recurring_rule(raw: dict[str, Any], *, existing_id: str | None = None) -> dict[str, Any]:
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("規則名稱不能為空")

    mode = str(raw.get("mode") or "self_transfer").strip()
    if mode not in ALLOWED_RECURRING_MODES:
        raise ValueError(f"不支援的規則模式：{mode}")

    source_account = str(raw.get("source_account") or "").strip()
    if not source_account:
        raise ValueError("請選擇扣款／轉出帳戶")

    target_account = str(raw.get("target_account") or "").strip()
    if mode == "self_transfer" and not target_account:
        raise ValueError("自轉雙分錄必須指定轉入帳戶")
    if mode == "self_transfer" and target_account == source_account:
        raise ValueError("轉出與轉入帳戶不能相同")

    raw_kw = raw.get("match_keywords")
    if isinstance(raw_kw, str):
        keywords = [k.strip() for k in re.split(r"[,，、\s]+", raw_kw) if k.strip()]
    elif isinstance(raw_kw, list):
        keywords = [str(k).strip() for k in raw_kw if str(k).strip()]
    else:
        keywords = []
    if not keywords:
        raise ValueError("請至少輸入 1 個辨識關鍵字（例如轉入行代碼 812、帳號後四碼或受款名稱）")

    expected_day_raw = raw.get("expected_day")
    expected_day: int | None = None
    if expected_day_raw is not None and str(expected_day_raw).strip() != "":
        expected_day = int(expected_day_raw)
        if not (1 <= expected_day <= 31):
            raise ValueError("每月預定扣款日必須在 1 到 31 之間")

    expected_amount_raw = raw.get("expected_amount")
    expected_amount: float | None = None
    if expected_amount_raw is not None and str(expected_amount_raw).strip() != "":
        expected_amount = float(expected_amount_raw)
        if expected_amount <= 0:
            raise ValueError("預期金額必須大於 0")

    grace_days = int(raw.get("grace_days") if raw.get("grace_days") is not None else 2)
    grace_days = max(0, min(15, grace_days))

    if mode == "self_transfer":
        category = "系統/轉帳"
        necessity = "N/A"
    else:
        category = str(raw.get("category") or "個人/公益").strip() or "個人/公益"
        necessity = str(raw.get("necessity") or "必要日常支出").strip() or "必要日常支出"

    project = str(raw.get("project") or "日常").strip() or "日常"
    rule_id = (existing_id or str(raw.get("id") or "").strip() or f"rule-{uuid.uuid4().hex[:8]}")

    return {
        "id": rule_id,
        "name": name,
        "enabled": bool(raw.get("enabled", True)),
        "mode": mode,
        "source_account": source_account,
        "target_account": target_account if mode == "self_transfer" else "",
        "match_keywords": keywords,
        "expected_day": expected_day,
        "expected_amount": expected_amount,
        "grace_days": grace_days,
        "remind_if_missing": bool(raw.get("remind_if_missing", True)),
        "category": category,
        "necessity": necessity,
        "project": project,
        "note": str(raw.get("note") or "").strip(),
    }


def upsert_recurring_rule(raw: dict[str, Any], *, rule_id: str | None = None, path: Path | None = None) -> dict[str, Any]:
    cfg = load_automation_config(path)
    rules = [dict(r) for r in (cfg.get("recurring_rules") or []) if isinstance(r, dict)]
    target_id = (rule_id or str(raw.get("id") or "").strip()) or None
    normalized = normalize_recurring_rule(raw, existing_id=target_id)

    replaced = False
    for idx, r in enumerate(rules):
        if str(r.get("id")) == normalized["id"]:
            rules[idx] = normalized
            replaced = True
            break
    if not replaced:
        rules.append(normalized)

    cfg["recurring_rules"] = rules
    save_automation_config(cfg, path)
    return normalized


def delete_recurring_rule(rule_id: str, *, path: Path | None = None) -> bool:
    cfg = load_automation_config(path)
    rules = [dict(r) for r in (cfg.get("recurring_rules") or []) if isinstance(r, dict)]
    new_rules = [r for r in rules if str(r.get("id")) != str(rule_id)]
    if len(new_rules) == len(rules):
        return False
    cfg["recurring_rules"] = new_rules
    save_automation_config(cfg, path)
    return True


def update_statement_source_enabled(source_id: str, enabled: bool, *, path: Path | None = None) -> dict[str, Any] | None:
    cfg = load_automation_config(path)
    sources = [dict(s) for s in (cfg.get("statement_sources") or []) if isinstance(s, dict)]
    updated: dict[str, Any] | None = None
    for s in sources:
        if str(s.get("id")) == str(source_id):
            s["enabled"] = bool(enabled)
            updated = s
            break
    if updated is None:
        return None
    cfg["statement_sources"] = sources
    save_automation_config(cfg, path)
    return updated


def match_recurring_rule(
    *,
    payment_method: str,
    searchable_text: str,
    amount: float | None = None,
    rules: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Match an extracted email transaction against enabled recurring rules.

    Matching logic:
    - Rule must be enabled.
    - If rule.source_account is set, payment_method (if known & != N/A) should match it,
      or source_account appears in searchable_text.
    - At least one keyword from rule.match_keywords must appear in searchable_text
      (case-insensitive). If multiple rules match, prefer the one with more keyword hits
      and closer expected_amount.
    """
    active = [r for r in (rules if rules is not None else list_recurring_rules()) if r.get("enabled", True)]
    haystack = (searchable_text or "").lower()
    pay = (payment_method or "").strip()

    best_rule: dict[str, Any] | None = None
    best_score = -1

    for rule in active:
        src = str(rule.get("source_account") or "").strip()
        if src:
            pay_matches = (pay == src) or (pay in ("", "N/A") and src.lower() in haystack)
            # Also accept TCB-BANK / 合作金庫 alias in email text when source_account is 合庫
            if not pay_matches and src == "合庫" and any(k in haystack for k in ("合庫", "合作金庫", "tcb-bank")):
                pay_matches = True
            if not pay_matches:
                continue

        kws = [str(k).strip().lower() for k in (rule.get("match_keywords") or []) if str(k).strip()]
        if not kws:
            continue
        hits = sum(1 for kw in kws if kw in haystack)
        if hits == 0:
            continue

        score = hits * 10
        exp_amt = rule.get("expected_amount")
        if exp_amt and amount is not None:
            try:
                if abs(float(amount) - float(exp_amt)) <= 5.0:
                    score += 5
            except Exception:
                pass
        if score > best_score:
            best_score = score
            best_rule = rule

    return best_rule


# ---------------------------------------------------------------------------
# Reporting Scopes (reporting.yaml)
# ---------------------------------------------------------------------------

def get_reporting_scopes_config(path: Path | None = None) -> dict[str, Any]:
    if path is not None:
        if not path.exists():
            return {"version": "1.0", "default_scope": "personal", "scopes": {}}
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return load_reporting_config()


def save_reporting_scope_update(
    scope_id: str,
    *,
    label: str | None = None,
    exclude_accounts: list[str] | None = None,
    exclude_projects: list[str] | None = None,
    include_accounts: list[str] | None = None,
    include_projects: list[str] | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    cfg_path = path or REPORTING_CONFIG_PATH
    cfg = get_reporting_scopes_config(path)
    scopes = dict(cfg.get("scopes") or {})
    if scope_id not in scopes:
        raise ValueError(f"找不到報表範圍：{scope_id}")

    sc = dict(scopes[scope_id] or {})
    if label is not None and label.strip():
        sc["label"] = label.strip()
    if exclude_accounts is not None:
        vals = sorted({str(x).strip() for x in exclude_accounts if str(x).strip()})
        if vals:
            sc["exclude_accounts"] = vals
        else:
            sc.pop("exclude_accounts", None)
    if exclude_projects is not None:
        vals = sorted({str(x).strip() for x in exclude_projects if str(x).strip()})
        if vals:
            sc["exclude_projects"] = vals
        else:
            sc.pop("exclude_projects", None)
    if include_accounts is not None:
        vals = sorted({str(x).strip() for x in include_accounts if str(x).strip()})
        if vals:
            sc["include_accounts"] = vals
        else:
            sc.pop("include_accounts", None)
    if include_projects is not None:
        vals = sorted({str(x).strip() for x in include_projects if str(x).strip()})
        if vals:
            sc["include_projects"] = vals
        else:
            sc.pop("include_projects", None)

    scopes[scope_id] = sc
    cfg["scopes"] = scopes
    dumped = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False, default_flow_style=False)
    _atomic_write_text(cfg_path, dumped)
    return cfg


# ---------------------------------------------------------------------------
# Local-only Bank Statement PDF Passwords (~/.openclaw/credentials/...)
# ---------------------------------------------------------------------------

def _mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 4:
        return "*" * len(s)
    return f"{s[:2]}{'*' * (len(s) - 4)}{s[-2:]}"


def _read_password_store(path: Path | None = None) -> dict[str, Any]:
    p = path or DEFAULT_PDF_PASSWORD_PATH
    if not p.exists():
        return {"default_password": "", "banks": {}, "updated_at": None}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("default_password", "")
            data.setdefault("banks", {})
            return data
    except Exception:
        pass
    return {"default_password": "", "banks": {}, "updated_at": None}


def get_pdf_password_status(
    *,
    password_path: Path | None = None,
    rules_path: Path | None = None,
) -> dict[str, Any]:
    """Return masked status only — never expose plaintext passwords over HTTP."""
    store = _read_password_store(password_path)
    default_pw = str(store.get("default_password") or "")
    bank_map = store.get("banks") or {}
    sources = list_statement_sources(rules_path, include_disabled=True)

    bank_entries: list[dict[str, Any]] = []
    for src in sources:
        sid = str(src.get("id") or "")
        pw = str(bank_map.get(sid) or "")
        bank_entries.append(
            {
                "id": sid,
                "bank": src.get("bank"),
                "kind": src.get("kind"),
                "label": src.get("label"),
                "enabled": bool(src.get("enabled", True)),
                "has_override": bool(pw),
                "masked": _mask_secret(pw),
            }
        )

    return {
        "store_path": str(password_path or DEFAULT_PDF_PASSWORD_PATH),
        "has_default": bool(default_pw),
        "default_masked": _mask_secret(default_pw),
        "updated_at": store.get("updated_at"),
        "sources": bank_entries,
    }


def update_pdf_passwords(
    *,
    default_password: str | None = None,
    clear_default: bool = False,
    bank_overrides: dict[str, str | None] | None = None,
    password_path: Path | None = None,
) -> dict[str, Any]:
    """Persist local PDF passwords with chmod 600.

    - Passing default_password=None leaves existing default untouched.
    - Passing clear_default=True clears default_password.
    - In bank_overrides: non-empty string sets override; empty string "" clears override; None leaves untouched.
    """
    p = password_path or DEFAULT_PDF_PASSWORD_PATH
    store = _read_password_store(p)
    banks = dict(store.get("banks") or {})

    if clear_default:
        store["default_password"] = ""
    elif default_password is not None and default_password.strip() != "":
        store["default_password"] = default_password.strip()

    if isinstance(bank_overrides, dict):
        for sid, val in bank_overrides.items():
            if val is None:
                continue
            cleaned = str(val).strip()
            if cleaned == "":
                banks.pop(str(sid), None)
            else:
                banks[str(sid)] = cleaned

    store["banks"] = banks
    store["updated_at"] = datetime.now(TAIPEI_TZ).isoformat()
    _atomic_write_text(p, json.dumps(store, ensure_ascii=False, indent=2) + "\n", mode=0o600)
    return get_pdf_password_status(password_path=p)


def candidate_passwords_for_source(source_id: str, *, password_path: Path | None = None) -> list[str]:
    """Return ordered deduplicated list of passwords to try locally when decrypting a bank PDF."""
    store = _read_password_store(password_path)
    raw_list: list[str] = []
    bank_pw = str((store.get("banks") or {}).get(source_id) or "").strip()
    def_pw = str(store.get("default_password") or "").strip()

    for pw in (bank_pw, def_pw):
        if not pw:
            continue
        for variant in (pw, pw.upper(), pw.lower()):
            if variant and variant not in raw_list:
                raw_list.append(variant)
    return raw_list
