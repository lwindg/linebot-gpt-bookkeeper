# -*- coding: utf-8 -*-
"""Personal settings, kept in a separate private repository.

This repository is public. Account names, transfer rules, reporting scopes and
the owner's identifiers live in BOOKKEEPER_PRIVATE_DIR (default: a sibling
directory named "bookkeeper-private"). Without it, the app runs on the
*.example.yaml files. See docs/PRIVATE_CONFIG.md.
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PUBLIC_CONFIG_DIR = _REPO_ROOT / "app" / "config"
PRIVATE_DIR = Path(
    os.getenv("BOOKKEEPER_PRIVATE_DIR", "").strip() or _REPO_ROOT.parent / "bookkeeper-private"
).expanduser()

# Tokens and passwords: never in either repository.
CREDENTIALS_HOME = Path.home() / ".openclaw"


def private_path(name: str) -> Path:
    """Where a private config file belongs. Settings pages write here."""
    return PRIVATE_DIR / name


def readable_path(name: str) -> Path:
    """The private file if present, otherwise the public example."""
    path = private_path(name)
    return path if path.exists() else _PUBLIC_CONFIG_DIR / f"{Path(name).stem}.example.yaml"


def load_private_yaml(name: str) -> dict[str, Any]:
    path = private_path(name)
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must be a mapping")
    return data


@lru_cache(maxsize=1)
def _profile() -> dict[str, Any]:
    data = load_private_yaml("profile.yaml")
    if not data:
        logger.info("No private profile in %s; using defaults", PRIVATE_DIR)
    return data


def owner_name() -> str:
    return str(_profile().get("owner_name") or "使用者")


def telegram_user_id() -> str:
    return str((_profile().get("telegram") or {}).get("user_id") or "")


def bot_handle() -> str:
    return str((_profile().get("telegram") or {}).get("bot_handle") or "Telegram bot")


def default_projects() -> list[str]:
    """Projects always offered in pickers, 日常 first."""
    extra = [str(p) for p in (_profile().get("default_projects") or [])]
    return list(dict.fromkeys(["日常", *extra]))


def report_commands() -> list[dict[str, str]]:
    """Extra Telegram commands, each reporting on one scope."""
    return [
        {k: str(c[k]) for k in ("command", "scope", "description")}
        for c in (_profile().get("report_commands") or [])
    ]


def prompt_hints(kind: str) -> list[str]:
    return [str(h) for h in ((_profile().get("prompt_hints") or {}).get(kind) or [])]
