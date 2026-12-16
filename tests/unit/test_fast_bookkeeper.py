# -*- coding: utf-8 -*-

from pathlib import Path

from app.dashboard_app import create_dashboard_app
from app.services.fast_bookkeeper import FastBookkeeper, FastBookkeeperResult


def test_fast_bookkeeper_dry_run_bookkeeping_and_lock(monkeypatch) -> None:
    class DummyLock:
        def __init__(self, user_id):
            self.user_id = user_id

        def get_payment_lock(self):
            return None

        def get_project_lock(self):
            return None

        def get_currency_lock(self):
            return None

        def get_reconcile_lock(self):
            return None

        def resolve_project_name(self, name):
            return ("登山行程", None)

    monkeypatch.setattr("app.services.fast_bookkeeper.LockService", DummyLock)
    monkeypatch.setattr("app.assistant_cli.LockService", DummyLock)
    monkeypatch.setattr("app.services.fast_bookkeeper.get_project_options", lambda kv: (["日常", "登山行程"], None))

    bk = FastBookkeeper(api_key="test-key", model="gemini-3.8-flash")
    monkeypatch.setattr(
        bk,
        "_call_gemini",
        lambda **kwargs: (
            {
                "intent": "bookkeeping",
                "transcript": "剛買煎包兩百五付現還刷狗卡買拿鐵一百二",
                "entries": [
                    {
                        "品項": "煎包",
                        "原幣金額": 250,
                        "付款方式": "現金",
                        "分類": "家庭/點心",
                        "必要性": "想吃想買但合理",
                    },
                    {
                        "品項": "拿鐵",
                        "原幣金額": 120,
                        "付款方式": "台新狗卡",
                        "分類": "家庭/飲品",
                        "必要性": "想吃想買但合理",
                    },
                ],
            },
            "gemini-3.8-flash",
        ),
    )

    res = bk.handle_audio(b"fake-m4a-bytes", mime_type="audio/mp4", user_id="1000000001", dry_run=True)
    assert res.status == "ok"
    assert res.intent == "bookkeeping"
    assert "煎包" in res.reply_text
    assert "台新狗卡" in res.reply_text
    assert len(res.data["entries"]) == 2

    # Test lock_set dry-run
    monkeypatch.setattr(
        bk,
        "_call_gemini",
        lambda **kwargs: ({"intent": "lock_set", "project": "登山"}, "gemini-3.8-flash"),
    )
    res_lock = bk.handle_text("鎖定登山行程", user_id="1000000001", dry_run=True)
    assert res_lock.status == "ok"
    assert res_lock.intent == "lock_set"
    assert "登山行程" in res_lock.reply_text


def test_quick_api_auth_and_endpoints(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BOOKKEEPER_QUICK_TOKEN", "secret-test-token")

    class FakeFastBK:
        def handle_text(self, text, *, user_id, dry_run=False):
            return FastBookkeeperResult(
                status="created" if not dry_run else "ok",
                intent="bookkeeping",
                reply_text=f"✅ 已記帳：{text}",
                model="gemini-3.8-flash",
            )

        def handle_audio(self, audio_bytes, *, mime_type, user_id, caption="", dry_run=False):
            return FastBookkeeperResult(
                status="ok",
                intent="bookkeeping",
                transcript="買拿鐵 120 狗卡",
                reply_text="🎙️ 「買拿鐵 120 狗卡」\n✅ 已記帳｜拿鐵 NT$120｜台新狗卡",
                model="gemini-3.8-flash",
            )

    monkeypatch.setattr("app.quick_api_app.FastBookkeeper", FakeFastBK)
    app = create_dashboard_app(tmp_path / "quick.db")
    client = app.test_client()

    # Unauthorized without Bearer token
    r_unauth = client.post("/api/quick/text", json={"text": "咖啡 100 狗卡"})
    assert r_unauth.status_code == 401

    headers = {"Authorization": "Bearer secret-test-token"}
    r_text = client.post("/api/quick/text", headers=headers, json={"text": "咖啡 100 狗卡", "dry_run": True})
    assert r_text.status_code == 200
    assert "咖啡 100 狗卡" in r_text.get_json()["reply_text"]

    r_voice = client.post(
        "/api/quick/voice?dry_run=1",
        headers=headers,
        data=b"fake-audio-data",
        content_type="audio/mp4",
    )
    assert r_voice.status_code == 200
    body = r_voice.get_json()
    assert body["transcript"] == "買拿鐵 120 狗卡"
    assert "台新狗卡" in body["reply_text"]

    # Isolated quick_api_app must NOT expose dashboard or summary routes
    from app.quick_api_app import create_quick_api_app

    q_client = create_quick_api_app().test_client()
    assert q_client.get("/health").status_code == 200
    assert q_client.get("/").status_code == 404
    assert q_client.get("/api/summary").status_code == 404
    assert q_client.post("/api/quick/text", json={"text": "x"}).status_code == 401
    assert q_client.post("/api/quick/text", headers=headers, json={"text": "咖啡 100 狗卡", "dry_run": True}).status_code == 200


def test_project_display_sorting_and_closest_recent_match() -> None:
    from datetime import date
    from app.shared.project_resolver import resolve_best_project, sort_projects_for_display

    opts = [
        "日常",
        "登山行程",
        "20250424-26 玉山",
        "20250906-07 玉山",
        "20260403-05 花蓮",
        "20260619-21 阿里山",
        "20260724-25 玉山",
        "20260731-0801 玉山",
        "20260826-0901 日本健行",
    ]
    today = date(2026, 12, 6)
    recent_dated, undated = sort_projects_for_display(opts, today=today, max_dated=4)
    assert recent_dated == [
        "20260826-0901 日本健行",
        "20260731-0801 玉山",
        "20260724-25 玉山",
        "20260619-21 阿里山",
    ]
    assert undated == ["登山行程"]

    assert resolve_best_project("玉山", opts, today=today) == "20260731-0801 玉山"
    assert resolve_best_project("日本", opts, today=today) == "20260826-0901 日本健行"
    assert resolve_best_project("登山行程", opts, today=today) == "登山行程"


def test_ingest_today_explicit_date_uses_current_time_not_235900(monkeypatch) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.assistant_cli import _build_entries_for_ingest

    class DummyLock:
        def __init__(self, user_id):
            pass

        def get_project_lock(self):
            return None

        def get_payment_lock(self):
            return None

        def get_currency_lock(self):
            return None

    monkeypatch.setattr("app.assistant_cli.LockService", DummyLock)
    now = datetime(2026, 12, 6, 14, 30, 0, tzinfo=ZoneInfo("Asia/Taipei"))

    # Today's date provided without time -> MUST NOT default to 235900
    entries_today = _build_entries_for_ingest(
        [{"日期": "2026-12-06", "品項": "拿鐵", "原幣金額": 100, "付款方式": "現金", "分類": "家庭/飲品", "必要性": "想吃想買但合理"}],
        user_id="u1",
        now=now,
    )
    assert entries_today[0].交易ID.startswith("20261206-")
    assert not entries_today[0].交易ID.endswith("235900")

    # Past date without time -> still uses 235900 (backdated rule)
    entries_past = _build_entries_for_ingest(
        [{"日期": "2026-12-01", "品項": "拿鐵", "原幣金額": 100, "付款方式": "現金", "分類": "家庭/飲品", "必要性": "想吃想買但合理"}],
        user_id="u1",
        now=now,
    )
    assert entries_past[0].交易ID == "20261201-235900"


def test_evaluate_amount_expression_and_safety() -> None:
    import pytest
    from app.assistant_cli import evaluate_amount_expression

    assert evaluate_amount_expression("75*3") == (225.0, "75×3", True)
    assert evaluate_amount_expression("75x3") == (225.0, "75×3", True)
    assert evaluate_amount_expression("７５×３") == (225.0, "75×3", True)
    assert evaluate_amount_expression("150+235") == (385.0, "150+235", True)
    assert evaluate_amount_expression("(120 + 140) * 0.9") == (234.0, "(120+140)×0.9", True)
    assert evaluate_amount_expression("1,200+350-50") == (1500.0, "1200+350-50", True)
    assert evaluate_amount_expression("180") == (180.0, "180", False)

    for bad in ("", "abc", "1/0", "2**100", "__import__('os').system('id')", "True+1"):
        with pytest.raises(ValueError):
            evaluate_amount_expression(bad)


def test_fast_bookkeeper_arithmetic_expression_overrides_llm_math_and_records_detail(monkeypatch) -> None:
    class DummyLock:
        def __init__(self, user_id):
            pass

        def get_payment_lock(self):
            return None

        def get_project_lock(self):
            return None

        def get_currency_lock(self):
            return None

        def get_reconcile_lock(self):
            return None

    monkeypatch.setattr("app.services.fast_bookkeeper.LockService", DummyLock)
    monkeypatch.setattr("app.assistant_cli.LockService", DummyLock)
    monkeypatch.setattr("app.services.fast_bookkeeper.get_project_options", lambda kv: (["日常"], None))

    bk = FastBookkeeper(api_key="test-key", model="gemini-3.8-flash")

    # 1) LLM miscalculates 75*3 as 200 -> Python must override to 225 and record "75×3"
    monkeypatch.setattr(
        bk,
        "_call_gemini",
        lambda **kwargs: (
            {
                "intent": "bookkeeping",
                "entries": [
                    {
                        "品項": "刈包",
                        "原幣金額": 200,
                        "金額算式": "75*3",
                        "付款方式": "現金",
                        "分類": "家庭/餐飲/午餐",
                        "必要性": "必要日常支出",
                    }
                ],
            },
            "gemini-3.8-flash",
        ),
    )
    res1 = bk.handle_text("刈包 75*3 現金", user_id="1000000001", dry_run=True)
    assert res1.status == "ok"
    assert res1.data["entries"][0]["原幣金額"] == 225.0
    assert res1.data["entries"][0]["明細說明"] == "75×3"
    assert "NT$225（75×3）" in res1.reply_text

    # 2) Multi-price single entry with existing detail "2份" -> merges to "2份 150+235" without nesting
    monkeypatch.setattr(
        bk,
        "_call_gemini",
        lambda **kwargs: (
            {
                "intent": "bookkeeping",
                "entries": [
                    {
                        "品項": "晚餐",
                        "原幣金額": 380,
                        "金額算式": "150+235",
                        "付款方式": "現金",
                        "分類": "家庭/餐飲/晚餐",
                        "必要性": "必要日常支出",
                        "明細說明": "2份",
                    }
                ],
            },
            "gemini-3.8-flash",
        ),
    )
    res2 = bk.handle_text("晚餐2份150+235現金", user_id="1000000001", dry_run=True)
    assert res2.status == "ok"
    assert res2.data["entries"][0]["原幣金額"] == 385.0
    assert res2.data["entries"][0]["明細說明"] == "2份 150+235"
    assert "NT$385（2份 150+235）" in res2.reply_text

    # 3) update_last with 金額算式 overrides miscalculated 原幣金額
    monkeypatch.setattr(
        bk,
        "_call_gemini",
        lambda **kwargs: (
            {
                "intent": "update_last",
                "fields": {"金額算式": "75*4", "原幣金額": 290},
            },
            "gemini-3.8-flash",
        ),
    )
    res3 = bk.handle_text("上一筆改成 75*4", user_id="1000000001", dry_run=True)
    assert res3.status == "ok"
    assert "300" in res3.reply_text
    assert "75×4" in res3.reply_text


def test_fast_bookkeeper_cancel_and_noise_guards(monkeypatch) -> None:
    class DummyLock:
        def __init__(self, user_id):
            pass

        def get_payment_lock(self):
            return None

        def get_project_lock(self):
            return None

        def get_currency_lock(self):
            return None

        def get_reconcile_lock(self):
            return None

    monkeypatch.setattr("app.services.fast_bookkeeper.LockService", DummyLock)
    monkeypatch.setattr("app.assistant_cli.LockService", DummyLock)
    monkeypatch.setattr("app.services.fast_bookkeeper.get_project_options", lambda kv: (["日常"], None))

    bk = FastBookkeeper(api_key="test-key", model="gemini-3.8-flash")

    # 1) Explicit cancel/mis-tap text short-circuits without calling Gemini
    gemini_called = False

    def fail_if_called(**kwargs):
        nonlocal gemini_called
        gemini_called = True
        raise AssertionError("Gemini should not be called for local cancel utterance")

    monkeypatch.setattr(bk, "_call_gemini", fail_if_called)
    for phrase in ("取消", "誤觸！", "沒事了", "算了", "不要記", "按錯了", "cancel"):
        res = bk.handle_text(phrase, user_id="1000000001")
        assert res.status == "cancelled"
        assert res.intent == "cancel"
        assert res.data["reason"] == "user_cancelled"
        assert not gemini_called

    # 2) Explicit undo phrase MUST NOT be caught as cancel
    undo_calls: list[str] = []
    monkeypatch.setattr(
        bk,
        "_call_gemini",
        lambda **kwargs: ({"intent": "undo", "transcript": "撤銷上一筆"}, "gemini-3.8-flash"),
    )
    monkeypatch.setattr(
        bk,
        "_exec_undo",
        lambda **kwargs: (
            undo_calls.append(kwargs["transcript"]),
            FastBookkeeperResult(status="ok", intent="undo", reply_text="↩️ 已撤銷"),
        )[1],
    )
    res_undo = bk.handle_text("撤銷上一筆", user_id="1000000001")
    assert res_undo.status == "ok"
    assert res_undo.intent == "undo"
    assert undo_calls == ["撤銷上一筆"]

    # 3) Voice transcript saying "取消" misclassified by LLM as undo -> forced to cancel, never runs undo
    undo_calls.clear()
    monkeypatch.setattr(
        bk,
        "_call_gemini",
        lambda **kwargs: ({"intent": "undo", "transcript": "取消"}, "gemini-3.8-flash"),
    )
    res_mis_undo = bk.handle_audio(b"fake-m4a-bytes", mime_type="audio/mp4", user_id="1000000001")
    assert res_mis_undo.status == "cancelled"
    assert res_mis_undo.intent == "cancel"
    assert res_mis_undo.data["reason"] == "user_cancelled"
    assert undo_calls == []

    # 4) LLM returns intent="cancel" for background noise / silence
    monkeypatch.setattr(
        bk,
        "_call_gemini",
        lambda **kwargs: (
            {"intent": "cancel", "transcript": "", "reason": "noise_or_empty"},
            "gemini-3.8-flash",
        ),
    )
    res_noise = bk.handle_audio(b"fake-m4a-bytes", mime_type="audio/mp4", user_id="1000000001")
    assert res_noise.status == "cancelled"
    assert res_noise.intent == "cancel"
    assert res_noise.data["reason"] == "noise_or_empty"
    assert "已略過" in res_noise.reply_text

    # 5) Hallucinated bookkeeping on silent/noise audio without caption -> blocked deterministically
    webhook_called = False
    monkeypatch.setattr(
        "app.services.fast_bookkeeper.send_to_webhook",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Webhook must not be called")),
    )
    for silent_t in ("", "   ", "[無聲]", "（背景雜音）", "(silence)", "..."):
        monkeypatch.setattr(
            bk,
            "_call_gemini",
            lambda _t=silent_t, **kwargs: (
                {
                    "intent": "bookkeeping",
                    "transcript": _t,
                    "entries": [
                        {
                            "品項": "幻覺咖啡",
                            "原幣金額": 100,
                            "付款方式": "現金",
                            "分類": "家庭/飲品",
                            "必要性": "想吃想買但合理",
                        }
                    ],
                },
                "gemini-3.8-flash",
            ),
        )
        res_halluc = bk.handle_audio(b"fake-m4a-bytes", mime_type="audio/mp4", user_id="1000000001")
        assert res_halluc.status == "cancelled"
        assert res_halluc.intent == "cancel"
        assert res_halluc.data["reason"] == "noise_or_empty"
        assert not webhook_called


def test_quick_api_voice_cancelled_does_not_echo_telegram(monkeypatch) -> None:
    monkeypatch.setenv("BOOKKEEPER_QUICK_TOKEN", "secret-test-token")
    echo_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "app.quick_api_app._best_effort_echo_telegram",
        lambda chat_id, text: (echo_calls.append((chat_id, text)), True)[1],
    )

    class FakeCancelBK:
        def handle_audio(self, audio_bytes, *, mime_type, user_id, caption="", dry_run=False):
            return FastBookkeeperResult(
                status="cancelled",
                intent="cancel",
                reply_text="⏹️ 未偵測到有效記帳語音，已略過。",
                model="gemini-3.8-flash",
                data={"reason": "noise_or_empty"},
            )

    monkeypatch.setattr("app.quick_api_app.FastBookkeeper", FakeCancelBK)
    from app.quick_api_app import create_quick_api_app

    client = create_quick_api_app().test_client()
    resp = client.post(
        "/api/quick/voice?notify_telegram=1",
        headers={"Authorization": "Bearer secret-test-token"},
        data=b"fake-audio-data",
        content_type="audio/mp4",
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["status"] == "cancelled"
    assert body["intent"] == "cancel"
    assert echo_calls == []


