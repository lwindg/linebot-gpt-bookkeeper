# -*- coding: utf-8 -*-
"""The app must run from a public checkout alone, and never write into it."""

import json
import os
import subprocess
import sys

from app.config import __file__ as _app_config_file
from app.services import automation_settings, local_ledger
from app.services.fast_bookkeeper import _compact_system_prompt
from app.shared import private_config
from app.telegram_bot import load_allowed_users
from datetime import datetime
from pathlib import Path

REPO = Path(_app_config_file).resolve().parents[1]


def test_private_settings_are_applied() -> None:
    assert private_config.default_projects() == ["日常", "社團"]
    assert load_allowed_users() == {"1000000001"}
    prompt = _compact_system_prompt(now=datetime(2026, 1, 1), locks={}, categories=[], payment_methods=[], projects=[])
    assert "合庫-社團：社團帳戶" in prompt
    assert "personal 或 club 或 all" in prompt


def test_settings_are_saved_to_the_private_directory() -> None:
    for path in (local_ledger.REPORTING_CONFIG_PATH, automation_settings.AUTOMATION_RULES_PATH):
        assert path.parent == private_config.PRIVATE_DIR


def test_runs_without_a_private_directory(tmp_path) -> None:
    code = """
import json
from app.services.automation_settings import list_statement_sources
from app.services.local_ledger import list_reporting_scopes
from app.shared.payment_resolver import normalize_payment_method
from app.telegram_bot import load_allowed_users
print(json.dumps([[s["id"] for s in list_reporting_scopes()], len(list_statement_sources()) > 0,
                  normalize_payment_method("合庫"), sorted(load_allowed_users())]))
"""
    env = {**os.environ, "BOOKKEEPER_PRIVATE_DIR": str(tmp_path / "missing"), "BOOKKEEPER_TG_ALLOWED_USERS": ""}
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO, env=env, capture_output=True, text=True, check=True)
    assert json.loads(out.stdout.splitlines()[-1]) == [["personal", "all"], True, "合庫", []]
