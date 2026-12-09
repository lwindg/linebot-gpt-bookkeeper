# -*- coding: utf-8 -*-
"""Unit tests for the dashboard floating quick bookkeeping widget & APIs."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from app import dashboard_app
from app.assistant_cli import _ASSISTANT_LAST_CREATED_KEY
from app.quick_api_app import create_quick_api_app
from app.services.fast_bookkeeper import FastBookkeeperResult


class _FakeKV:
    store: dict[str, Any] = {}

    def get(self, key: str):
        return self.store.get(key)

    def set(self, key: str, value: Any, ttl: int | None = None):
        self.store[key] = value
        return True


class _FakeLockService:
    state: dict[str, dict[str, str | None]] = {}

    def __init__(self, user_id: str):
        self.user_id = user_id
        self.state.setdefault(user_id, {"project": None, "payment": None, "currency": None})

    def get_project_lock(self):
        return self.state[self.user_id].get("project")

    def get_payment_lock(self):
        return self.state[self.user_id].get("payment")

    def get_currency_lock(self):
        return self.state[self.user_id].get("currency")

    def get_reconcile_lock(self):
        return None

    def set_project_lock(self, val: str):
        self.state[self.user_id]["project"] = val

    def set_payment_lock(self, val: str):
        self.state[self.user_id]["payment"] = val

    def set_currency_lock(self, val: str):
        self.state[self.user_id]["currency"] = val.upper()

    def remove_project_lock(self):
        self.state[self.user_id]["project"] = None

    def remove_payment_lock(self):
        self.state[self.user_id]["payment"] = None

    def remove_currency_lock(self):
        self.state[self.user_id]["currency"] = None

    def remove_all_locks(self):
        self.state[self.user_id] = {"project": None, "payment": None, "currency": None}

    def resolve_project_name(self, raw: str):
        if raw in ("2026-12-玉山", "社團", "日常"):
            return raw, None
        return None, f"找不到專案：{raw}"


class _FakeFastBookkeeper:
    calls: list[tuple[str, dict[str, Any]]] = []

    def handle_text(self, text: str, *, user_id: str, dry_run: bool = False) -> FastBookkeeperResult:
        self.calls.append(("text", {"text": text, "user_id": user_id, "dry_run": dry_run}))
        if dry_run:
            return FastBookkeeperResult(
                status="ok",
                intent="bookkeeping",
                reply_text=f"🧪 [預覽未入帳]｜{text}",
            )
        _FakeKV.store[_ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id)] = {"transaction_ids": ["tx-001"]}
        return FastBookkeeperResult(
            status="created",
            intent="bookkeeping",
            reply_text=f"✅ 已記帳｜{text}",
            data={"transaction_ids": ["tx-001"], "count": 1},
        )

    def handle_image(
        self,
        image_bytes: bytes,
        *,
        mime_type: str = "image/jpeg",
        user_id: str,
        caption: str = "",
        dry_run: bool = False,
    ) -> FastBookkeeperResult:
        self.calls.append(
            (
                "image",
                {
                    "size": len(image_bytes),
                    "mime_type": mime_type,
                    "user_id": user_id,
                    "caption": caption,
                    "dry_run": dry_run,
                },
            )
        )
        _FakeKV.store[_ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id)] = {"transaction_ids": ["tx-img-1"]}
        return FastBookkeeperResult(
            status="created",
            intent="bookkeeping",
            reply_text=f"✅ 已記帳｜收據辨識（{caption or '無備註'}）",
            data={"transaction_ids": ["tx-img-1"], "count": 1},
        )

    def _exec_undo(
        self,
        *,
        user_id: str,
        transcript: str,
        used_model: str,
        dry_run: bool,
    ) -> FastBookkeeperResult:
        self.calls.append(("undo", {"user_id": user_id, "dry_run": dry_run}))
        cached = _FakeKV.store.get(_ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id)) or {}
        tx_ids = cached.get("transaction_ids") or []
        if not tx_ids:
            return FastBookkeeperResult(status="clarify", intent="undo", reply_text="ℹ️ 近期沒有可撤銷的記帳紀錄。")
        _FakeKV.store[_ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id)] = {"transaction_ids": []}
        return FastBookkeeperResult(
            status="ok",
            intent="undo",
            reply_text=f"↩️ 已撤銷上一筆記帳（{len(tx_ids)} 筆：{', '.join(tx_ids)}）",
            data={"archived": tx_ids},
        )


def _setup_fakes(monkeypatch, tmp_path: Path):
    _FakeKV.store = {}
    _FakeLockService.state = {}
    _FakeFastBookkeeper.calls = []

    monkeypatch.setattr(dashboard_app, "KVStore", _FakeKV)
    monkeypatch.setattr(dashboard_app, "LockService", _FakeLockService)
    monkeypatch.setattr(dashboard_app, "FastBookkeeper", _FakeFastBookkeeper)
    monkeypatch.setattr(
        dashboard_app,
        "get_project_options",
        lambda kv, force_refresh=False: (["2026-12-玉山", "2026-11-合歡山", "日常", "社團"], None),
    )

    app = dashboard_app.create_dashboard_app(tmp_path / "ledger.db")
    return app.test_client()


def test_widget_rendered_on_all_dashboard_pages(monkeypatch, tmp_path: Path):
    client = _setup_fakes(monkeypatch, tmp_path)
    for route in ("/", "/statements", "/settings"):
        resp = client.get(route)
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert 'id="qbFab"' in html
        assert 'id="qbPanel"' in html
        assert "/api/bookkeep/text" in html


def test_bookkeep_status_and_lock_lifecycle(monkeypatch, tmp_path: Path):
    client = _setup_fakes(monkeypatch, tmp_path)

    r0 = client.get("/api/bookkeep/status")
    assert r0.status_code == 200
    d0 = r0.get_json()
    assert d0["status"] == "ok"
    assert d0["has_undo"] is False
    assert d0["locks"] == {"project": None, "payment": None, "currency": None}
    assert "2026-12-玉山" in d0["projects"]
    assert "JPY" in d0["currencies"]

    # Set project + payment + currency locks
    r1 = client.post(
        "/api/bookkeep/lock",
        json={"project": "2026-12-玉山", "payment": "狗卡", "currency": "jpy"},
    )
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1["locks"]["project"] == "2026-12-玉山"
    assert d1["locks"]["payment"] == "台新狗卡"
    assert d1["locks"]["currency"] == "JPY"

    # Clear single lock via empty string
    r2 = client.post("/api/bookkeep/lock", json={"project": ""})
    assert r2.status_code == 200
    assert r2.get_json()["locks"]["project"] is None
    assert r2.get_json()["locks"]["payment"] == "台新狗卡"

    # Clear all via /unlock text shortcut
    r3 = client.post("/api/bookkeep/text", json={"text": "/unlock"})
    assert r3.status_code == 200
    d3 = r3.get_json()
    assert d3["intent"] == "lock_clear"
    assert d3["locks"] == {"project": None, "payment": None, "currency": None}
    assert _FakeFastBookkeeper.calls == []


def test_bookkeep_text_image_and_undo_flow(monkeypatch, tmp_path: Path):
    client = _setup_fakes(monkeypatch, tmp_path)

    # Empty text rejected
    bad = client.post("/api/bookkeep/text", json={"text": "   "})
    assert bad.status_code == 400

    # Dry-run does not trigger ledger_changed
    dry = client.post("/api/bookkeep/text", json={"text": "午餐 180 狗卡", "dry_run": True})
    assert dry.status_code == 200
    assert dry.get_json()["ledger_changed"] is False

    # Normal text booking triggers ledger_changed & enables undo
    created = client.post("/api/bookkeep/text", json={"text": "午餐 180 狗卡"})
    assert created.status_code == 200
    cd = created.get_json()
    assert cd["status"] == "created"
    assert cd["ledger_changed"] is True
    assert cd["has_undo"] is True

    # Undo button endpoint archives and marks ledger_changed
    undone = client.post("/api/bookkeep/undo")
    assert undone.status_code == 200
    ud = undone.get_json()
    assert ud["status"] == "ok"
    assert ud["intent"] == "undo"
    assert ud["ledger_changed"] is True
    assert ud["has_undo"] is False

    # Image upload without file returns 400
    no_img = client.post("/api/bookkeep/image", data={})
    assert no_img.status_code == 400

    # Valid receipt image upload
    img_resp = client.post(
        "/api/bookkeep/image",
        data={
            "image": (io.BytesIO(b"\x89PNG\r\n\x1a\nfake-png"), "receipt.png"),
            "caption": "台新狗卡",
        },
        content_type="multipart/form-data",
    )
    assert img_resp.status_code == 200
    id_data = img_resp.get_json()
    assert id_data["status"] == "created"
    assert id_data["ledger_changed"] is True
    assert id_data["has_undo"] is True
    last_call = _FakeFastBookkeeper.calls[-1]
    assert last_call[0] == "image"
    assert last_call[1]["mime_type"] == "image/png"
    assert last_call[1]["caption"] == "台新狗卡"


def test_quick_api_public_app_does_not_expose_bookkeep_endpoints():
    public_client = create_quick_api_app().test_client()
    assert public_client.get("/api/bookkeep/status").status_code == 404
    assert public_client.post("/api/bookkeep/text", json={"text": "hi"}).status_code == 404
    assert public_client.post("/api/bookkeep/image").status_code == 404
    assert public_client.post("/api/bookkeep/lock", json={}).status_code == 404
    assert public_client.post("/api/bookkeep/undo").status_code == 404
