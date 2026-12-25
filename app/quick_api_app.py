# -*- coding: utf-8 -*-
"""Isolated Quick Multimodal Bookkeeping API (for iPhone Shortcuts / Tailscale Funnel).

Exposes ONLY token-authenticated /api/quick/* endpoints (voice, text, image,
projects, lock) and /health. Does NOT expose the financial dashboard, ledger
summaries, or transaction history.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
from pathlib import Path

import requests
from flask import Blueprint, Flask, jsonify, request

from app.assistant_cli import _lock_snapshot
from app.services.fast_bookkeeper import FastBookkeeper
from app.services.kv_store import KVStore
from app.services.lock_service import LockService
from app.services.project_options import get_project_options
from app.shared.payment_resolver import _get_canonical_methods, normalize_payment_method
from app.shared.private_config import CREDENTIALS_HOME, telegram_user_id
from app.shared.project_resolver import resolve_best_project, sort_projects_for_display

DEFAULT_USER_ID = telegram_user_id()
QUICK_TOKEN_PATH = CREDENTIALS_HOME / "credentials" / "bookkeeper-quick.token"
DEDICATED_TG_BOT_TOKEN_PATH = CREDENTIALS_HOME / "credentials" / "bookkeeper-tg-bot.token"
OPENCLAW_CONFIG_PATH = CREDENTIALS_HOME / "openclaw.json"


def load_quick_token() -> str:
    env_tok = os.getenv("BOOKKEEPER_QUICK_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if QUICK_TOKEN_PATH.exists():
        return QUICK_TOKEN_PATH.read_text(encoding="utf-8").strip()
    return ""


def _best_effort_echo_telegram(chat_id: str, text: str) -> bool:
    if not chat_id or not text:
        return False
    tokens: list[str] = []
    # Prefer dedicated bookkeeping bot so echoes stay out of OpenClaw main chat.
    env_bk_tok = os.getenv("BOOKKEEPER_TG_BOT_TOKEN", "").strip()
    if env_bk_tok:
        tokens.append(env_bk_tok)
    elif DEDICATED_TG_BOT_TOKEN_PATH.exists():
        t = DEDICATED_TG_BOT_TOKEN_PATH.read_text(encoding="utf-8").strip()
        if t:
            tokens.append(t)

    env_tok = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if env_tok and env_tok not in tokens:
        tokens.append(env_tok)
    elif OPENCLAW_CONFIG_PATH.exists():
        try:
            cfg = json.loads(OPENCLAW_CONFIG_PATH.read_text(encoding="utf-8"))
            t = (((cfg.get("channels") or {}).get("telegram") or {}).get("botToken") or "").strip()
            if t and t not in tokens:
                tokens.append(t)
        except Exception:
            pass

    for tok in tokens:
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{tok}/sendMessage",
                json={"chat_id": chat_id, "text": text},
                timeout=10,
            )
            if resp.status_code == 200:
                return True
        except Exception:
            continue
    return False


def _detect_audio_mime(filename: str | None, content_type: str | None) -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith("audio/"):
        if ct in ("audio/x-m4a", "audio/m4a"):
            return "audio/mp4"
        return ct
    ext = Path(filename or "").suffix.lower()
    return {
        ".m4a": "audio/mp4",
        ".mp4": "audio/mp4",
        ".ogg": "audio/ogg",
        ".oga": "audio/ogg",
        ".opus": "audio/ogg",
        ".wav": "audio/wav",
        ".mp3": "audio/mpeg",
        ".aac": "audio/aac",
        ".caf": "audio/mp4",
    }.get(ext, "audio/mp4")


def _detect_image_mime(filename: str | None, content_type: str | None) -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith("image/"):
        return ct
    ext = Path(filename or "").suffix.lower()
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".heic": "image/heic",
    }.get(ext, "image/jpeg")


def _bool_flag(val: object, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def create_quick_api_blueprint() -> Blueprint:
    bp = Blueprint("quick_api", __name__)

    def _check_quick_auth():
        expected = load_quick_token()
        if not expected:
            return jsonify({"status": "error", "error": "quick API token not configured"}), 503
        auth = (request.headers.get("Authorization") or "").strip()
        provided = ""
        if auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
        if not provided:
            provided = (request.headers.get("X-API-Key") or "").strip()
        if not provided or not hmac.compare_digest(provided, expected):
            return jsonify({"status": "error", "error": "unauthorized"}), 401
        return None

    @bp.post("/api/quick/text")
    def api_quick_text():
        err_resp = _check_quick_auth()
        if err_resp is not None:
            return err_resp

        body = request.get_json(silent=True)
        if isinstance(body, dict):
            text = str(body.get("text") or "").strip()
            user_id = str(body.get("user_id") or request.args.get("user_id") or DEFAULT_USER_ID).strip()
            dry_run = _bool_flag(body.get("dry_run"), default=_bool_flag(request.args.get("dry_run"), False))
            notify_tg = _bool_flag(body.get("notify_telegram"), default=_bool_flag(request.args.get("notify_telegram"), False))
        else:
            text = request.get_data(as_text=True).strip()
            user_id = str(request.args.get("user_id") or DEFAULT_USER_ID).strip()
            dry_run = _bool_flag(request.args.get("dry_run"), False)
            notify_tg = _bool_flag(request.args.get("notify_telegram"), False)

        if not text:
            return jsonify({"status": "clarify", "reply_text": "請提供記帳內容。"}), 400

        try:
            res = FastBookkeeper().handle_text(text, user_id=user_id, dry_run=dry_run)
        except Exception as exc:
            return jsonify({"status": "error", "reply_text": f"❌ 處理失敗：{exc}"}), 500

        if notify_tg and not dry_run and res.status in ("created", "ok"):
            _best_effort_echo_telegram(user_id, res.reply_text)

        return jsonify(res.to_dict()), 200

    @bp.post("/api/quick/voice")
    def api_quick_voice():
        err_resp = _check_quick_auth()
        if err_resp is not None:
            return err_resp

        user_id = str(request.form.get("user_id") or request.args.get("user_id") or DEFAULT_USER_ID).strip()
        caption = str(request.form.get("caption") or request.args.get("caption") or "").strip()
        dry_run = _bool_flag(request.form.get("dry_run") or request.args.get("dry_run"), False)
        notify_tg = _bool_flag(request.form.get("notify_telegram") or request.args.get("notify_telegram"), False)

        upload = request.files.get("audio") or request.files.get("file")
        if upload is not None:
            audio_bytes = upload.read()
            mime = _detect_audio_mime(upload.filename, request.form.get("mime") or upload.mimetype)
        else:
            audio_bytes = request.get_data()
            mime = _detect_audio_mime(
                request.args.get("filename"),
                request.args.get("mime") or request.content_type,
            )

        if not audio_bytes:
            return jsonify({"status": "error", "reply_text": "未收到語音資料。"}), 400

        try:
            res = FastBookkeeper().handle_audio(
                audio_bytes,
                mime_type=mime,
                user_id=user_id,
                caption=caption,
                dry_run=dry_run,
            )
        except Exception as exc:
            return jsonify({"status": "error", "reply_text": f"❌ 語音處理失敗：{exc}"}), 500

        if notify_tg and not dry_run and res.status in ("created", "ok"):
            _best_effort_echo_telegram(user_id, res.reply_text)

        return jsonify(res.to_dict()), 200

    @bp.post("/api/quick/image")
    def api_quick_image():
        err_resp = _check_quick_auth()
        if err_resp is not None:
            return err_resp

        user_id = str(request.form.get("user_id") or request.args.get("user_id") or DEFAULT_USER_ID).strip()
        caption = str(request.form.get("caption") or request.args.get("caption") or "").strip()
        dry_run = _bool_flag(request.form.get("dry_run") or request.args.get("dry_run"), False)
        notify_tg = _bool_flag(request.form.get("notify_telegram") or request.args.get("notify_telegram"), False)

        upload = request.files.get("image") or request.files.get("file")
        if upload is not None:
            img_bytes = upload.read()
            mime = _detect_image_mime(upload.filename, request.form.get("mime") or upload.mimetype)
        else:
            img_bytes = request.get_data()
            mime = _detect_image_mime(
                request.args.get("filename"),
                request.args.get("mime") or request.content_type,
            )

        if not img_bytes:
            return jsonify({"status": "error", "reply_text": "未收到圖片資料。"}), 400

        try:
            res = FastBookkeeper().handle_image(
                img_bytes,
                mime_type=mime,
                user_id=user_id,
                caption=caption,
                dry_run=dry_run,
            )
        except Exception as exc:
            return jsonify({"status": "error", "reply_text": f"❌ 圖片辨識失敗：{exc}"}), 500

        if notify_tg and not dry_run and res.status in ("created", "ok"):
            _best_effort_echo_telegram(user_id, res.reply_text)

        return jsonify(res.to_dict()), 200

    @bp.get("/api/quick/projects")
    def api_quick_projects():
        err_resp = _check_quick_auth()
        if err_resp is not None:
            return err_resp
        user_id = str(request.args.get("user_id") or DEFAULT_USER_ID).strip()
        projects, _err = get_project_options(KVStore(), force_refresh=True)
        recent_dated, undated = sort_projects_for_display(projects or [], max_dated=4)
        locks = _lock_snapshot(LockService(user_id))
        return jsonify({"status": "ok", "locks": locks, "projects": recent_dated + undated, "recent_dated": recent_dated})

    @bp.post("/api/quick/lock")
    def api_quick_lock():
        err_resp = _check_quick_auth()
        if err_resp is not None:
            return err_resp
        body = request.get_json(silent=True) or {}
        user_id = str(body.get("user_id") or request.args.get("user_id") or DEFAULT_USER_ID).strip()
        lock = LockService(user_id)

        clear = str(body.get("clear") or "").strip().lower()
        if clear == "all":
            lock.remove_all_locks()
            return jsonify({"status": "ok", "reply_text": "🔓 已解除所有鎖定", "locks": _lock_snapshot(lock)})
        if clear == "project":
            lock.remove_project_lock()
        elif clear == "payment":
            lock.remove_payment_lock()
        elif clear == "currency":
            lock.remove_currency_lock()

        changes: list[str] = []
        if body.get("project"):
            raw_proj = str(body["project"])
            resolved, err = lock.resolve_project_name(raw_proj)
            if not resolved:
                opts, _ = get_project_options(KVStore())
                resolved = resolve_best_project(raw_proj, opts or [])
            if not resolved:
                return jsonify({"status": "error", "reply_text": err or "找不到專案"}), 400
            lock.set_project_lock(resolved)
            changes.append(f"專案 → {resolved}")
        if body.get("payment"):
            norm = normalize_payment_method(str(body["payment"]))
            canonical = set(_get_canonical_methods())
            if canonical and norm not in canonical:
                return jsonify({"status": "error", "reply_text": f"無效付款方式：{body['payment']}"}), 400
            lock.set_payment_lock(norm)
            changes.append(f"付款 → {norm}")
        if body.get("currency"):
            lock.set_currency_lock(str(body["currency"]))
            changes.append(f"幣別 → {str(body['currency']).upper()}")

        reply = ("🔒 已鎖定：" + "；".join(changes)) if changes else "🔓 已更新鎖定狀態"
        return jsonify({"status": "ok", "reply_text": reply, "locks": _lock_snapshot(lock)})

    return bp


def create_quick_api_app() -> Flask:
    app = Flask(__name__)
    app.config["JSON_AS_ASCII"] = False
    app.register_blueprint(create_quick_api_blueprint())

    @app.get("/health")
    def health():
        return jsonify({"status": "ok", "service": "bookkeeper-quick-api"})

    return app


def main() -> int:
    ap = argparse.ArgumentParser(description="Run isolated Bookkeeper Quick API server")
    ap.add_argument("--host", default=os.getenv("QUICK_API_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.getenv("QUICK_API_PORT", "8766")))
    args = ap.parse_args()

    app = create_quick_api_app()
    print(f"Bookkeeper Quick API running at http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
