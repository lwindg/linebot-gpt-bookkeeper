# -*- coding: utf-8 -*-
"""Lightweight multimodal fast bookkeeper powered by Gemini Flash.

Handles colloquial text, raw audio (.m4a / .ogg / .wav), and receipt images
in a single structured Gemini API call, then validates and writes through the
deterministic bookkeeper pipeline (Notion + KV + local SQLite cache).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import requests
import yaml

from app.assistant_cli import (
    _ASSISTANT_LAST_CREATED_KEY,
    _best_effort_sync_local_cache,
    _build_entries_for_ingest,
    _entry_to_dict,
    _lock_snapshot,
    _merge_expression_into_detail,
    evaluate_amount_expression,
)
from app.gpt.types import BookkeepingEntry
from app.processor import process_with_parser
from app.services import audio_guard
from app.services.kv_store import KVStore
from app.services.local_ledger import LocalLedger, list_reporting_scopes, delete_by_transaction_ids_if_exists
from app.services.lock_service import LockService
from app.services.notion_service import NotionService
from app.services.project_options import get_project_options
from app.services.report_renderer import format_telegram_summary, render_report_png
from app.services.webhook_sender import send_multiple_webhooks, send_to_webhook
from app.shared.category_resolver import resolve_category_input
from app.shared.necessity_resolver import is_allowed_necessity, normalize_necessity
from app.shared.payment_resolver import _get_canonical_methods, normalize_payment_method
from app.shared.private_config import CREDENTIALS_HOME, owner_name, prompt_hints
from app.shared.project_resolver import resolve_best_project, sort_projects_for_display

logger = logging.getLogger(__name__)

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
_REPO_ROOT = Path(__file__).resolve().parents[2]
_OPENCLAW_ENV_PATH = CREDENTIALS_HOME / ".env"
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
FALLBACK_GEMINI_MODEL = "gemini-2.5-flash"

_WEEKDAY_ZH = ["一", "二", "三", "四", "五", "六", "日"]

_UNDO_REFERENCE_KEYWORDS = (
    "上一筆",
    "上筆",
    "剛才",
    "剛剛",
    "前筆",
    "前一筆",
    "undo",
    "回滾",
    "撤銷",
)

_CANCEL_EXACT_PHRASES = frozenset(
    {
        "取消",
        "取消記帳",
        "取消這次",
        "取消本次",
        "先取消",
        "不記",
        "不記了",
        "不要記",
        "不要記了",
        "不用記",
        "不用記了",
        "別記",
        "別記了",
        "誤觸",
        "按錯",
        "按錯了",
        "點錯",
        "點錯了",
        "不小心按到",
        "不小心點到",
        "沒事",
        "沒事了",
        "算了",
        "不用",
        "不用了",
        "不要",
        "不要了",
        "講錯",
        "講錯重來",
        "重來",
        "cancel",
        "nevermind",
        "nothing",
    }
)

_NOISE_TRANSCRIPT_MARKERS = frozenset(
    {
        "無聲",
        "靜音",
        "雜音",
        "環境音",
        "環境雜音",
        "背景音",
        "背景雜音",
        "音樂",
        "背景音樂",
        "空白",
        "無人聲",
        "無語音",
        "聽不清",
        "無法辨識",
        "silence",
        "silent",
        "blank_audio",
        "blankaudio",
        "nospeech",
        "noaudio",
        "noise",
        "backgroundnoise",
        "inaudible",
        "unintelligible",
        "music",
    }
)

_MUTATING_INTENTS = frozenset(
    {
        "bookkeeping",
        "cashflow",
        "undo",
        "update_last",
        "lock_set",
        "lock_clear",
        "advance_settle",
    }
)

# cashflow_type -> (outgoing tx type, category)
_CASHFLOW_LEGS = {
    "transfer": ("轉帳", "系統/轉帳"),
    "withdrawal": ("提款", "系統/提款"),
    "card_payment": ("轉帳", "系統/繳卡費"),
}

_STRIP_PUNCT_RE = re.compile(r"[\s。，、！？!?.,;；:：…~～\-_（）()\[\]【】「」『』\"'／/]+")


def _normalize_utterance(text: str) -> str:
    return _STRIP_PUNCT_RE.sub("", (text or "").strip()).lower()


def _is_cancel_utterance(text: str) -> bool:
    norm = _normalize_utterance(text)
    if not norm:
        return False
    if any(kw in norm for kw in _UNDO_REFERENCE_KEYWORDS):
        return False
    return norm in _CANCEL_EXACT_PHRASES


def _is_empty_or_noise_transcript(transcript: str) -> bool:
    norm = _normalize_utterance(transcript)
    if not norm:
        return True
    return norm in _NOISE_TRANSCRIPT_MARKERS


def load_gemini_api_key() -> str:
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if key:
        return key
    if _OPENCLAW_ENV_PATH.exists():
        for line in _OPENCLAW_ENV_PATH.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            if k.strip() == "GEMINI_API_KEY":
                val = v.strip().strip("\"'")
                if val:
                    return val
    raise RuntimeError("GEMINI_API_KEY not found in environment or ~/.openclaw/.env")


def _load_allowed_categories() -> list[str]:
    cfg_path = _REPO_ROOT / "app" / "config" / "classifications.yaml"
    if not cfg_path.exists():
        return []
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    cats_map = data.get("categories") or {}
    out: list[str] = []
    for _group, items in cats_map.items():
        if isinstance(items, list):
            for it in items:
                s = str(it).strip()
                if s:
                    out.append(s)
    return out


def _compact_system_prompt(
    *,
    now: datetime,
    locks: dict[str, Any],
    categories: list[str],
    payment_methods: list[str],
    projects: list[str],
) -> str:
    today = now.strftime("%Y-%m-%d")
    wd = _WEEKDAY_ZH[now.weekday()]
    time_now = now.strftime("%H:%M")

    active_locks = {k: v for k, v in locks.items() if v and k != "reconcile"}
    lock_str = json.dumps(active_locks, ensure_ascii=False) if active_locks else "無"
    recent_dated, undated = sort_projects_for_display(projects, today=now.date(), max_dated=6)
    ordered_projects = recent_dated + undated
    proj_sample = "、".join(ordered_projects[:20]) if ordered_projects else "日常"
    pay_list = "、".join(m for m in payment_methods if m != "N/A")
    cat_list = "、".join(categories)

    private_accounts = "".join(f"- {hint}\n" for hint in prompt_hints("payment_aliases"))
    report_examples = "".join(f"「{ex}」" for ex in ("這週花多少", "畫上個月報表圖", *prompt_hints("report_examples")))
    scope_ids = " 或 ".join(s["id"] for s in list_reporting_scopes())

    return f"""你是 {owner_name()} 的個人記帳解析引擎。請將使用者的文字、語音或收據圖片精準轉為單一 JSON 物件（只輸出合法 JSON，不要 markdown 圍欄）。

現在時間（台北）：{today}（週{wd}）{time_now}
目前鎖定狀態：{lock_str}

【語音／口語專詞與諧音校正（極重要）】
- 台新狗卡：狗卡、狗狗卡、鷗卡、夠卡、勾卡、gogo
- FlyGo 信用卡：灰狗、灰狗卡、黑狗、飛狗、flygo
- 大戶信用卡：大戶、大虎、大湖、遠銀大戶
- 大戶網銀：大戶網銀、大戶銀行
- 富邦 Costco：富邦、好市多卡、costco
- 聯邦綠卡：綠卡、聯邦、連邦
- 星展永續卡：星展、永續卡
- 華南紅：華南紅、華南洪
{private_accounts}- Suica：Suica、西瓜卡
- 蝦皮：蝦皮、蝦皮錢包、蝦皮帳戶、蝦皮餘額（注意：若同時提到其他卡片如「蝦皮買衛生紙 300 狗卡」，蝦皮是賣場／品項而非付款方式，付款方式應為台新狗卡；僅在明確以蝦皮帳戶／錢包付款時填 蝦皮）
- 現金：現金、付現

【允許的付款方式】
{pay_list}

【允許的分類（只能從這裡選，不可自創）】
{cat_list}

【近期已知專案】
日常、{proj_sample}

【必要性（每筆支出獨立判斷，必選其一）】
- 必要日常支出：基本正餐、食材、通勤、公用事業、必要醫療、學費
- 想吃想買但合理：咖啡、甜點、一般外食升級、興趣或日常小額選購
- 療癒性支出：語意明確為慰藉、放鬆、自我照顧或慶祝
- 衝動購物（提醒）：語意顯示臨時、重複、失控或明知不需要

【代墊與多人分帳規則（重要）】
- 單人代墊（如「幫同事墊計程車 300 現金」）：1 筆，`代墊狀態: "代墊"`、`收款支付對象: "同事"`。
- 別人先墊（如「弟先墊晚餐 500」）：1 筆，`代墊狀態: "需支付"`、`收款支付對象: "弟"`、`付款方式: "N/A"`。
- 請客不收（如「請同事喝飲料 200 狗卡」）：1 筆，`代墊狀態: "不索取"`。
- 【多人均分自動拆 2 筆】：當使用者提到「N 人均分／平分（我先墊／團費）」且自己也在其中（例：「接駁車 6000 狗卡 5 人均分我先墊」）：
  - 在 `entries` 產出**同批次 2 筆**（兩筆金額加總必須嚴格等於原總金額，方便信用卡整批對帳）：
    1) 自己份額：`原幣金額 = round(總額 / N)`、`代墊狀態: "無"`、`收款支付對象: ""`、`明細說明: "共 N 人均分（總額 ...）"`
    2) 代墊份額：`品項: "<原品項>（幫團員代墊 N-1 人）"`、`原幣金額 = 總額 - 自己份額`、`代墊狀態: "代墊"`、`收款支付對象: "團員"`（若提到具體對象則填對象）
  - 若未提均分人數（例：「接駁車 6000 狗卡 幫團員代墊」），則只記 1 筆整筆 `6000`、`代墊狀態: "代墊"`、`收款支付對象: "團員"`。
- 【收回代墊／團員還款（負數沖銷）】：當使用者說「收回 XXX 代墊 4800 合庫」「團員還我玉山公費 1200 現金」「小明還飯錢 300 轉台新」：
  - 記為 1 筆**負數支出**以自動沖銷真實支出（不計入收入）：
    - `交易類型: "支出"`、`原幣金額: -4800`（負數）、`分類: "折抵/回饋"`、`必要性: "必要日常支出"`、`付款方式: 收到款的帳戶`、`代墊狀態: "代墊"`、`收款支付對象: "團員"（或還款人）`、`專案: 對應行程專案`。

【算式、單價×數量與多價合併規則（重要）】
- 當輸入包含**單價×數量**（如「刈包 75*3 現金」「刈包 75x3 現金」「刈包 75元3個 現金」「三個刈包一個七十五」）或**同品項／同一餐多項金額加總或扣折**（如「晚餐2份150+235現金」「午餐 150+235-30 狗卡」「咖啡 (120+140)*0.9 狗卡」）：
  - **合併記為 1 筆**，不要拆成多筆同品項。
  - 在該筆填入 `"金額算式"`（純數學算式字串，僅含數字與 `+ - * / ()`，如 `"75*3"`、`"150+235"`、`"150+235-30"`、`"(120+140)*0.9"`）；系統會由 Python 精準計算並自動覆寫 `原幣金額`，同時把算式寫入 `明細說明`。
  - 若有份數或簡短補充可放在 `明細說明`（例：`晚餐2份150+235現金` → `品項: "晚餐"`、`金額算式: "150+235"`、`明細說明: "2份"`）。
- 若明確列出**不同品項各自金額**（如「刈包 75 豆漿 30 現金」），仍照常拆成多筆。

【輸出 JSON 格式（依意圖選一種）】
1. 一般記帳（支出／收入／多筆／收據）：
{{
  "intent": "bookkeeping",
  "transcript": "(若輸入為語音，填寫完整繁體中文逐字稿；文字輸入可省略)",
  "entries": [
    {{
      "日期": "未提日期請填 null（系統會自動帶今日與當下時間）；有明確提到昨天／前天／特定日期才填 YYYY-MM-DD",
      "時間": "HH:MM（有明確提到幾點才填，否則 null）",
      "品項": "精簡乾淨的品項名稱（去除買了／花了／元／付款詞）",
      "原幣別": "TWD（或 JPY/USD/EUR/CNY 等，若未提且無幣別鎖則 TWD）",
      "原幣金額": 數字（折扣或退款可為負數）,
      "金額算式": "選填；若有單價×數量或加減乘除算式請填純算式字串（如 75*3、150+235），無則省略或 null",
      "付款方式": "從允許清單選，未提則省略或 null 讓系統套用鎖定",
      "分類": "必須完全符合允許分類清單",
      "交易類型": "支出 或 收入",
      "專案": "未提則省略或 null 讓系統套用專案鎖；若有提登山／旅遊專案請對照已知專案",
      "必要性": "支出必填四選一；收入填 N/A",
      "代墊狀態": "無 / 代墊 / 需支付 / 不索取",
      "收款支付對象": "有對象才填，否則空字串",
      "明細說明": "補充說明，可空字串"
    }}
  ]
}}

2. 現金流雙分錄（轉帳／提款／繳卡費／儲值卡加值，例如「合庫繳富邦卡費 8857」「台新提款 5000」「摩斯卡儲值 500 大戶」）：
{{"intent": "cashflow", "transcript": "...", "cashflow_type": "transfer / withdrawal / card_payment / other", "from_account": "錢從哪個帳戶或卡片出去（從允許的付款方式選，未提則 null）", "to_account": "錢進到哪個帳戶或卡片（從允許的付款方式選，未提則 null）", "amount": 數字, "currency": "TWD（未提則 TWD）", "date": "同一般記帳的日期規則，未提則 null", "item": "精簡品項（如：摩斯卡儲值、合庫繳富邦卡費）", "normalized_text": "標準化現金流句（如：合庫轉帳到台新 Richart 5000）"}}
- 【儲值卡加值】：替允許付款方式中的儲值工具（MOS 卡／摩斯卡、星巴克隨行卡、Suica、Line Pay、蝦皮）儲值或加值，是 transfer 而非支出：被儲值的卡一律是 to_account，另一個付款工具一律是 from_account，與語序無關。
  例：「摩斯卡儲值 500 元大戶」→ cashflow_type "transfer"、from_account "大戶信用卡"、to_account "MOS 卡"、amount 500、item "摩斯卡儲值"。
- 悠遊卡加值／自動加值例外：視為交通支出（分類 交通/車資，付款方式為出錢的卡片），用 bookkeeping。
- 替不在允許付款方式中的服務儲值（遊戲點數、eTag、OpenRouter 等）仍是一般支出，用 bookkeeping。
- 用儲值卡買東西（如「摩斯早餐 205 摩斯卡」）是一般支出，用 bookkeeping。
- 轉帳給他人、換匯或收入類現金流：cashflow_type 填 "other"，內容寫在 normalized_text。

3. 設定／切換會話鎖定（如「鎖定玉山行程」「切到日本健行」「先鎖定付款現金」「鎖幣別日圓」）：
{{"intent": "lock_set", "transcript": "...", "payment": "選填", "project": "選填", "currency": "選填"}}

4. 解除鎖定（如「解除鎖定」「解鎖專案」「不鎖付款了」）：
{{"intent": "lock_clear", "transcript": "...", "payment": false, "project": false, "currency": false, "all": true}}

5. 查看目前鎖定狀態（如「現在鎖什麼」「鎖定狀態」）：
{{"intent": "lock_status", "transcript": "..."}}

6. 撤銷／回滾「已經入帳的上一筆」（必須明確提到「上一筆／剛才那筆／剛剛記錯／undo／回滾」，不可與「取消本次誤觸錄音」混淆）：
{{"intent": "undo", "transcript": "..."}}

7. 修改上一筆（如「上一筆改成 350」「上一筆改狗卡」「分類改點心」）：
{{"intent": "update_last", "transcript": "...", "fields": {{"原幣金額": 350}}}}

8. 查詢報表／圖表（如{report_examples}）：
{{"intent": "report", "transcript": "...", "mode": "weekly 或 monthly", "month": "YYYY-MM（選填）", "days": 7, "scope": "{scope_ids}", "want_chart": true}}

9. 查詢目前待收回代墊／待支付清單（如「查代墊」「還有誰欠我錢」「奇萊南華代墊還差多少」）：
{{"intent": "advance_status", "transcript": "..."}}

10. 結清某專案代墊（把該專案下代墊改為已收款，如「奇萊南華代墊結清」「奇萊南華代墊已收齊」）：
{{"intent": "advance_settle", "transcript": "...", "project": "對應專案名稱（對照近期已知專案）"}}

11. 取消本次輸入／誤觸／空白或雜音（最高優先級防呆）：
- 當使用者表示誤觸或取消本次輸入（如「取消」「誤觸」「沒事」「算了」「不要記」「不用記」「取消記帳」「按錯了」「講錯重來」），且未明確要求撤銷「上一筆」時；
- 或語音為空白／無聲／僅有環境雜音、口袋摩擦聲、呼吸聲、聽不清的片段，或僅為旁人聊天／與記帳無關的背景對話時：
- 一律輸出 cancel，嚴禁腦補編造記帳項目，也絕不可誤判為 undo：
{{"intent": "cancel", "transcript": "(若有聽清人聲則填逐字稿，純雜音或無聲請填空字串)", "reason": "user_cancelled 或 noise_or_empty"}}

12. 資訊不足無法入帳（僅用於確有記帳或操作意圖但缺關鍵欄位，如說了買午餐卻漏講金額）：
{{"intent": "clarify", "transcript": "...", "message": "簡短追問缺漏的資訊"}}
"""


@dataclass
class FastBookkeeperResult:
    status: str  # ok / created / clarify / cancelled / error
    intent: str
    reply_text: str
    transcript: str = ""
    model: str = ""
    image_path: str | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": self.status,
            "intent": self.intent,
            "reply_text": self.reply_text,
            "model": self.model,
        }
        if self.transcript:
            out["transcript"] = self.transcript
        if self.image_path:
            out["image_path"] = self.image_path
        if self.data:
            out["data"] = self.data
        return out


class FastBookkeeper:
    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        fallback_model: str | None = None,
    ):
        self.api_key = api_key or load_gemini_api_key()
        self.model = (model or os.getenv("FAST_BK_GEMINI_MODEL", "") or DEFAULT_GEMINI_MODEL).strip()
        self.fallback_model = (fallback_model or os.getenv("FAST_BK_GEMINI_FALLBACK", "") or FALLBACK_GEMINI_MODEL).strip()

    def _call_gemini(
        self,
        *,
        system_prompt: str,
        user_parts: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], str]:
        models_to_try = [self.model]
        if self.fallback_model and self.fallback_model != self.model:
            models_to_try.append(self.fallback_model)

        last_err: Exception | None = None
        for model_name in models_to_try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
            payload = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": user_parts}],
                "generationConfig": {
                    "temperature": 0.1,
                    "responseMimeType": "application/json",
                },
            }
            try:
                resp = requests.post(url, params={"key": self.api_key}, json=payload, timeout=45)
                if resp.status_code in (404, 429, 500, 503) and model_name != models_to_try[-1]:
                    logger.warning("Gemini model %s returned %s, falling back", model_name, resp.status_code)
                    last_err = RuntimeError(f"Gemini {model_name} HTTP {resp.status_code}: {resp.text[:200]}")
                    continue
                if resp.status_code != 200:
                    raise RuntimeError(f"Gemini {model_name} HTTP {resp.status_code}: {resp.text[:300]}")
                body = resp.json()
                candidates = body.get("candidates") or []
                if not candidates:
                    raise RuntimeError(f"Gemini {model_name} returned no candidates")
                parts = ((candidates[0].get("content") or {}).get("parts") or [])
                raw_text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
                # Strip accidental markdown code fences if any
                if raw_text.startswith("```"):
                    raw_text = raw_text.strip("`")
                    if raw_text.lower().startswith("json"):
                        raw_text = raw_text[4:].strip()
                parsed = json.loads(raw_text)
                if not isinstance(parsed, dict):
                    raise RuntimeError("Gemini output was not a JSON object")
                return parsed, model_name
            except Exception as exc:
                last_err = exc
                if model_name != models_to_try[-1]:
                    logger.warning("Gemini model %s failed (%s), trying fallback", model_name, exc)
                    continue
                raise

        raise last_err or RuntimeError("Gemini call failed")

    def _build_context_prompt(self, user_id: str) -> str:
        now = datetime.now(TAIPEI_TZ)
        locks = _lock_snapshot(LockService(user_id))
        categories = _load_allowed_categories()
        payment_methods = _get_canonical_methods()
        projects, _err = get_project_options(KVStore())
        return _compact_system_prompt(
            now=now,
            locks=locks,
            categories=categories,
            payment_methods=payment_methods,
            projects=projects or [],
        )

    def handle_text(self, text: str, *, user_id: str, dry_run: bool = False) -> FastBookkeeperResult:
        clean = (text or "").strip()
        if not clean:
            return FastBookkeeperResult(status="clarify", intent="clarify", reply_text="請輸入記帳內容或指令。")
        if _is_cancel_utterance(clean):
            return self._make_cancel_result(transcript=clean, used_model="local-guard", reason="user_cancelled")
        sys_prompt = self._build_context_prompt(user_id)
        parsed, used_model = self._call_gemini(
            system_prompt=sys_prompt,
            user_parts=[{"text": clean}],
        )
        return self._dispatch(parsed, user_id=user_id, used_model=used_model, dry_run=dry_run)

    def handle_audio(
        self,
        audio_bytes: bytes,
        *,
        mime_type: str = "audio/mp4",
        user_id: str,
        caption: str = "",
        dry_run: bool = False,
    ) -> FastBookkeeperResult:
        if not audio_bytes:
            return FastBookkeeperResult(status="error", intent="error", reply_text="收到的語音檔是空的。")
        has_caption = bool((caption or "").strip())
        if not has_caption and audio_guard.is_silent(audio_bytes):
            return self._make_cancel_result(transcript="", used_model="local-guard", reason="noise_or_empty")

        sys_prompt = self._build_context_prompt(user_id)
        b64 = base64.b64encode(audio_bytes).decode("ascii")
        audio_part = {"inlineData": {"mimeType": mime_type, "data": b64}}
        parts: list[dict[str, Any]] = [
            audio_part,
            {
                "text": (
                    "請先完整聽寫這段語音成繁體中文放到 transcript，再依照系統規則校正專詞並輸出對應 JSON。"
                    "若音檔為無聲、純環境雜音、非記帳背景對話，或使用者說取消／誤觸／沒事／算了／不要記，"
                    "請直接輸出 intent='cancel'，切勿腦補記帳，也勿誤判為 undo。"
                    + (f" 補充文字：{caption}" if caption else "")
                )
            },
        ]
        # Verify in parallel so the extra call adds little latency.
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            heard = None if has_caption else pool.submit(
                self._call_gemini,
                system_prompt=audio_guard.TRANSCRIBE_PROMPT,
                user_parts=[audio_part, {"text": "Is there human speech in this clip? Transcribe it if so."}],
            )
            parsed, used_model = self._call_gemini(system_prompt=sys_prompt, user_parts=parts)
            if heard is not None:
                rejected = self._reject_unverified_speech(parsed, heard, used_model=used_model)
                if rejected is not None:
                    return rejected
        finally:
            pool.shutdown(wait=False)
        return self._dispatch(
            parsed,
            user_id=user_id,
            used_model=used_model,
            dry_run=dry_run,
            is_audio=True,
            has_caption=has_caption,
        )

    def _reject_unverified_speech(
        self,
        parsed: dict[str, Any],
        heard: Future[tuple[dict[str, Any], str]],
        *,
        used_model: str,
    ) -> FastBookkeeperResult | None:
        """Return a no-write result unless an independent transcription backs up `parsed`."""
        transcript = str(parsed.get("transcript") or "").strip()
        # These never write: _dispatch already turns them into a cancel.
        if (
            str(parsed.get("intent") or "").strip().lower() in ("cancel", "ignore", "noop")
            or _is_empty_or_noise_transcript(transcript)
            or _is_cancel_utterance(transcript)
        ):
            return None

        try:
            verdict, _model = heard.result()
        except Exception as exc:
            logger.warning("Speech verification failed (%s)", type(exc).__name__)
            return FastBookkeeperResult(
                status="clarify",
                intent="clarify",
                reply_text="⚠️ 無法確認語音內容，未寫入。請再試一次。",
                transcript=transcript,
                model=used_model,
            )

        heard_text = str(verdict.get("transcript") or "").strip()
        if verdict.get("has_speech") is False or _is_empty_or_noise_transcript(heard_text):
            return self._make_cancel_result(transcript="", used_model=used_model, reason="noise_or_empty")
        if audio_guard.transcripts_agree(transcript, heard_text):
            return None
        logger.info("Rejected audio: transcripts disagree")
        return FastBookkeeperResult(
            status="clarify",
            intent="clarify",
            reply_text="⏹️ 沒聽清楚，未寫入。若是誤按可忽略，要記帳請再說一次。",
            model=used_model,
            data={"reason": "transcript_mismatch"},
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
        if not image_bytes:
            return FastBookkeeperResult(status="error", intent="error", reply_text="收到的圖片是空的。")
        sys_prompt = self._build_context_prompt(user_id)
        b64 = base64.b64encode(image_bytes).decode("ascii")
        parts: list[dict[str, Any]] = [
            {"inlineData": {"mimeType": mime_type, "data": b64}},
            {
                "text": (
                    "這是一張收據或消費截圖，請辨識品項、金額、日期、時間與折扣（折扣為負數，分類選 折扣/優惠 或 折抵/回饋），輸出 bookkeeping JSON。"
                    + (f" 使用者備註：{caption}" if caption else "")
                )
            },
        ]
        parsed, used_model = self._call_gemini(system_prompt=sys_prompt, user_parts=parts)
        return self._dispatch(parsed, user_id=user_id, used_model=used_model, dry_run=dry_run)

    # ------------------------------------------------------------------
    # Intent dispatcher (all writes strictly validated & deterministic)
    # ------------------------------------------------------------------
    @staticmethod
    def _make_cancel_result(
        *,
        transcript: str,
        used_model: str,
        reason: str = "user_cancelled",
    ) -> FastBookkeeperResult:
        clean_t = "" if _is_empty_or_noise_transcript(transcript) else transcript.strip()
        if reason == "noise_or_empty" or not clean_t:
            reply = "⏹️ 未偵測到有效記帳語音，已略過。"
            final_reason = "noise_or_empty" if reason == "noise_or_empty" else "user_cancelled"
        else:
            reply = f"🎙️ 「{clean_t}」\n⏹️ 已取消本次記帳（未寫入）。"
            final_reason = reason
        return FastBookkeeperResult(
            status="cancelled",
            intent="cancel",
            reply_text=reply,
            transcript=clean_t,
            model=used_model,
            data={"reason": final_reason},
        )

    def _dispatch(
        self,
        parsed: dict[str, Any],
        *,
        user_id: str,
        used_model: str,
        dry_run: bool,
        is_audio: bool = False,
        has_caption: bool = False,
    ) -> FastBookkeeperResult:
        intent = str(parsed.get("intent") or "").strip().lower()
        transcript = str(parsed.get("transcript") or "").strip()

        if intent in ("cancel", "ignore", "noop"):
            raw_reason = str(parsed.get("reason") or "").strip().lower()
            reason = "noise_or_empty" if raw_reason == "noise_or_empty" or _is_empty_or_noise_transcript(transcript) else "user_cancelled"
            return self._make_cancel_result(transcript=transcript, used_model=used_model, reason=reason)

        # Deterministic guard 1: explicit cancel/mis-tap utterance must never trigger undo/bookkeeping
        if transcript and _is_cancel_utterance(transcript):
            return self._make_cancel_result(transcript=transcript, used_model=used_model, reason="user_cancelled")

        # Deterministic guard 2: empty/noise audio without caption must never hallucinate mutating actions
        if is_audio and not has_caption and intent in _MUTATING_INTENTS and _is_empty_or_noise_transcript(transcript):
            return self._make_cancel_result(transcript="", used_model=used_model, reason="noise_or_empty")

        if intent == "clarify":
            msg = str(parsed.get("message") or "資訊不太完整，請補充品項或金額。").strip()
            return FastBookkeeperResult(
                status="clarify",
                intent="clarify",
                reply_text=msg,
                transcript=transcript,
                model=used_model,
            )

        if intent == "bookkeeping":
            return self._exec_bookkeeping(parsed, user_id=user_id, transcript=transcript, used_model=used_model, dry_run=dry_run)

        if intent == "cashflow":
            return self._exec_cashflow(parsed, user_id=user_id, transcript=transcript, used_model=used_model, dry_run=dry_run)

        if intent == "lock_set":
            return self._exec_lock_set(parsed, user_id=user_id, transcript=transcript, used_model=used_model, dry_run=dry_run)

        if intent == "lock_clear":
            return self._exec_lock_clear(parsed, user_id=user_id, transcript=transcript, used_model=used_model, dry_run=dry_run)

        if intent == "lock_status":
            snap = _lock_snapshot(LockService(user_id))
            lines = ["📌 目前鎖定狀態："]
            if snap.get("project"):
                lines.append(f"• 專案：{snap['project']}")
            if snap.get("payment"):
                lines.append(f"• 付款方式：{snap['payment']}")
            if snap.get("currency"):
                lines.append(f"• 幣別：{snap['currency']}")
            if len(lines) == 1:
                lines = ["ℹ️ 目前沒有任何鎖定（專案為日常，付款與幣別依每筆輸入）。"]
            return FastBookkeeperResult(
                status="ok",
                intent="lock_status",
                reply_text="\n".join(lines),
                transcript=transcript,
                model=used_model,
                data=snap,
            )

        if intent == "undo":
            return self._exec_undo(user_id=user_id, transcript=transcript, used_model=used_model, dry_run=dry_run)

        if intent == "update_last":
            return self._exec_update_last(parsed, user_id=user_id, transcript=transcript, used_model=used_model, dry_run=dry_run)

        if intent == "report":
            return self._exec_report(parsed, transcript=transcript, used_model=used_model)

        if intent == "advance_status":
            return self._exec_advance_status(transcript=transcript, used_model=used_model)

        if intent == "advance_settle":
            return self._exec_advance_settle(parsed, user_id=user_id, transcript=transcript, used_model=used_model, dry_run=dry_run)

        return FastBookkeeperResult(
            status="clarify",
            intent="unknown",
            reply_text="我不太確定這句是要記帳、切換鎖定還是查報表，可以再說清楚一點嗎？",
            transcript=transcript,
            model=used_model,
            data={"raw": parsed},
        )

    def _exec_bookkeeping(
        self,
        parsed: dict[str, Any],
        *,
        user_id: str,
        transcript: str,
        used_model: str,
        dry_run: bool,
    ) -> FastBookkeeperResult:
        try:
            entries = _build_entries_for_ingest(parsed, user_id=user_id)
        except ValueError as exc:
            return FastBookkeeperResult(
                status="clarify",
                intent="bookkeeping",
                reply_text=f"欄位確認失敗：{exc}",
                transcript=transcript,
                model=used_model,
                data={"raw": parsed},
            )

        if dry_run:
            reply = self._format_created_reply(entries, transcript=transcript, dry_run=True)
            return FastBookkeeperResult(
                status="ok",
                intent="bookkeeping",
                reply_text=reply,
                transcript=transcript,
                model=used_model,
                data={"dry_run": True, "entries": [_entry_to_dict(e) for e in entries]},
            )

        ok = True
        if len(entries) == 1:
            ok = send_to_webhook(entries[0], user_id=user_id)
        else:
            _s, failure = send_multiple_webhooks(entries, user_id=user_id)
            ok = failure == 0

        tx_ids = [e.交易ID for e in entries if e.交易ID]
        if ok and user_id and tx_ids:
            KVStore().set(_ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id), {"transaction_ids": tx_ids}, ttl=1800)
        if ok:
            _best_effort_sync_local_cache(entries)

        if not ok:
            return FastBookkeeperResult(
                status="error",
                intent="bookkeeping",
                reply_text="❌ 寫入 Notion 失敗，請稍後再試。",
                transcript=transcript,
                model=used_model,
            )

        reply = self._format_created_reply(entries, transcript=transcript, dry_run=False)
        return FastBookkeeperResult(
            status="created",
            intent="bookkeeping",
            reply_text=reply,
            transcript=transcript,
            model=used_model,
            data={"transaction_ids": tx_ids, "count": len(entries), "entries": [_entry_to_dict(e) for e in entries]},
        )

    @staticmethod
    def _build_cashflow_entries(parsed: dict[str, Any], *, fallback_text: str, user_id: str) -> list[BookkeepingEntry]:
        """Build both legs of a cashflow; raise ValueError with a user-facing message if unclear."""
        kind = str(parsed.get("cashflow_type") or "").strip().lower()
        source = normalize_payment_method(str(parsed.get("from_account") or ""))
        target = normalize_payment_method(str(parsed.get("to_account") or ""))
        if kind == "withdrawal" and not target:
            target = "日圓現金" if "日圓" in source else "現金"

        if kind in _CASHFLOW_LEGS and source and target and source != target and parsed.get("amount"):
            out_type, category = _CASHFLOW_LEGS[kind]
            shared = {
                "日期": parsed.get("date"),
                "品項": str(parsed.get("item") or "").strip() or f"{source} → {target}",
                "原幣別": parsed.get("currency") or "TWD",
                "原幣金額": parsed["amount"],
                "分類": category,
                "必要性": "N/A",
            }
            try:
                return _build_entries_for_ingest(
                    [
                        {**shared, "交易類型": out_type, "付款方式": source},
                        {**shared, "交易類型": "收入", "付款方式": target},
                    ],
                    user_id=user_id,
                )
            except ValueError as exc:
                raise ValueError(f"欄位確認失敗：{exc}") from exc

        need_more = "無法確認這筆轉帳，未寫入。請補充來源帳戶、目標帳戶與金額（如：大戶轉帳到摩斯卡 500）。"
        norm_text = str(parsed.get("normalized_text") or fallback_text or "").strip()
        if not norm_text:
            raise ValueError(need_more)
        res = process_with_parser(norm_text, skip_gpt=True, user_id=user_id)
        if res.intent == "error" or not res.entries:
            raise ValueError(res.error_message or need_more)
        # The parser re-detects intent by keyword and treats anything it misses as an expense.
        if res.intent != "cashflow_intents":
            raise ValueError(need_more)
        return list(res.entries)

    def _exec_cashflow(
        self,
        parsed: dict[str, Any],
        *,
        user_id: str,
        transcript: str,
        used_model: str,
        dry_run: bool,
    ) -> FastBookkeeperResult:
        try:
            entries = self._build_cashflow_entries(parsed, fallback_text=transcript, user_id=user_id)
        except ValueError as exc:
            return FastBookkeeperResult(
                status="clarify",
                intent="cashflow",
                reply_text=str(exc),
                transcript=transcript,
                model=used_model,
            )

        if dry_run:
            reply = self._format_created_reply(entries, transcript=transcript, dry_run=True)
            return FastBookkeeperResult(
                status="ok",
                intent="cashflow",
                reply_text=reply,
                transcript=transcript,
                model=used_model,
                data={"dry_run": True, "entries": [_entry_to_dict(e) for e in entries]},
            )

        if len(entries) == 1:
            ok = send_to_webhook(entries[0], user_id=user_id)
        else:
            _s, failure = send_multiple_webhooks(entries, user_id=user_id)
            ok = failure == 0

        tx_ids = [e.交易ID for e in entries if e.交易ID]
        if ok and user_id and tx_ids:
            KVStore().set(_ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id), {"transaction_ids": tx_ids}, ttl=1800)
        if ok:
            _best_effort_sync_local_cache(entries)

        if not ok:
            return FastBookkeeperResult(status="error", intent="cashflow", reply_text="❌ 現金流寫入 Notion 失敗。", transcript=transcript, model=used_model)

        return FastBookkeeperResult(
            status="created",
            intent="cashflow",
            reply_text=self._format_created_reply(entries, transcript=transcript, dry_run=False),
            transcript=transcript,
            model=used_model,
            data={"transaction_ids": tx_ids, "count": len(entries)},
        )

    def _exec_lock_set(
        self,
        parsed: dict[str, Any],
        *,
        user_id: str,
        transcript: str,
        used_model: str,
        dry_run: bool,
    ) -> FastBookkeeperResult:
        lock = LockService(user_id)
        changes: list[str] = []

        raw_pay = str(parsed.get("payment") or "").strip()
        if raw_pay:
            norm_pay = normalize_payment_method(raw_pay)
            canonical = set(_get_canonical_methods())
            if canonical and norm_pay not in canonical:
                return FastBookkeeperResult(
                    status="clarify",
                    intent="lock_set",
                    reply_text=f"找不到付款方式「{raw_pay}」，請使用既有卡片或帳戶名稱。",
                    transcript=transcript,
                    model=used_model,
                )
            if not dry_run:
                lock.set_payment_lock(norm_pay)
            changes.append(f"付款方式 → {norm_pay}")

        raw_proj = str(parsed.get("project") or "").strip()
        if raw_proj:
            resolved, err = lock.resolve_project_name(raw_proj)
            if not resolved:
                # Fallback to best closest-similarity + most-recent-date match
                opts, _ = get_project_options(KVStore())
                resolved = resolve_best_project(raw_proj, opts or [], today=datetime.now(TAIPEI_TZ).date())
            if not resolved:
                return FastBookkeeperResult(
                    status="clarify",
                    intent="lock_set",
                    reply_text=err or f"找不到相近專案「{raw_proj}」。",
                    transcript=transcript,
                    model=used_model,
                )
            if not dry_run:
                lock.set_project_lock(resolved)
            changes.append(f"專案 → {resolved}")

        raw_cur = str(parsed.get("currency") or "").strip()
        if raw_cur:
            if not dry_run:
                lock.set_currency_lock(raw_cur)
            changes.append(f"幣別 → {raw_cur.upper()}")

        if not changes:
            return FastBookkeeperResult(status="clarify", intent="lock_set", reply_text="請問要鎖定哪個專案、付款方式或幣別？", transcript=transcript, model=used_model)

        prefix = "🧪 [預覽] " if dry_run else "🔒 已鎖定："
        header = f"🎙️ 「{transcript}」\n" if transcript else ""
        return FastBookkeeperResult(
            status="ok",
            intent="lock_set",
            reply_text=header + prefix + "；".join(changes),
            transcript=transcript,
            model=used_model,
            data=_lock_snapshot(lock) if not dry_run else {"planned": changes},
        )

    def _exec_lock_clear(
        self,
        parsed: dict[str, Any],
        *,
        user_id: str,
        transcript: str,
        used_model: str,
        dry_run: bool,
    ) -> FastBookkeeperResult:
        lock = LockService(user_id)
        clear_all = bool(parsed.get("all")) or not any(
            bool(parsed.get(k)) for k in ("payment", "project", "currency")
        )
        cleared: list[str] = []
        if clear_all:
            if not dry_run:
                lock.remove_all_locks()
            cleared = ["所有鎖定（專案／付款／幣別）"]
        else:
            if parsed.get("project"):
                if not dry_run:
                    lock.remove_project_lock()
                cleared.append("專案")
            if parsed.get("payment"):
                if not dry_run:
                    lock.remove_payment_lock()
                cleared.append("付款方式")
            if parsed.get("currency"):
                if not dry_run:
                    lock.remove_currency_lock()
                cleared.append("幣別")

        header = f"🎙️ 「{transcript}」\n" if transcript else ""
        return FastBookkeeperResult(
            status="ok",
            intent="lock_clear",
            reply_text=header + "🔓 已解除：" + "、".join(cleared),
            transcript=transcript,
            model=used_model,
            data={"cleared": cleared},
        )

    def _exec_undo(
        self,
        *,
        user_id: str,
        transcript: str,
        used_model: str,
        dry_run: bool,
    ) -> FastBookkeeperResult:
        kv = KVStore()
        cached = kv.get(_ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id))
        tx_ids = cached.get("transaction_ids") if isinstance(cached, dict) else []
        if not tx_ids:
            return FastBookkeeperResult(status="clarify", intent="undo", reply_text="ℹ️ 近期沒有可撤銷的記帳紀錄。", transcript=transcript, model=used_model)
        if dry_run:
            return FastBookkeeperResult(status="ok", intent="undo", reply_text=f"🧪 [預覽] 將撤銷：{', '.join(tx_ids)}", transcript=transcript, model=used_model)

        notion = NotionService()
        archived: list[str] = []
        failed: list[str] = []
        for tid in tx_ids:
            if notion.archive_by_transaction_id(str(tid), ignore_missing=True):
                archived.append(str(tid))
            else:
                failed.append(str(tid))
        try:
            kv.set(_ASSISTANT_LAST_CREATED_KEY.format(user_id=user_id), {"transaction_ids": []}, ttl=60)
        except Exception:
            pass
        if archived:
            try:
                delete_by_transaction_ids_if_exists(archived)
            except Exception:
                pass
        if failed:
            return FastBookkeeperResult(status="error", intent="undo", reply_text=f"⚠️ 部分撤銷失敗：{', '.join(failed)}", transcript=transcript, model=used_model)
        return FastBookkeeperResult(
            status="ok",
            intent="undo",
            reply_text=f"↩️ 已撤銷上一筆記帳（{len(archived)} 筆：{', '.join(archived)}）",
            transcript=transcript,
            model=used_model,
            data={"archived": archived},
        )

    def _exec_update_last(
        self,
        parsed: dict[str, Any],
        *,
        user_id: str,
        transcript: str,
        used_model: str,
        dry_run: bool,
    ) -> FastBookkeeperResult:
        raw_fields = parsed.get("fields")
        if not isinstance(raw_fields, dict) or not raw_fields:
            return FastBookkeeperResult(status="clarify", intent="update_last", reply_text="請問要把上一筆的哪個欄位改成什麼？", transcript=transcript, model=used_model)

        # Normalize & validate updated fields before touching Notion
        fields: dict[str, Any] = {}
        expr_display = ""
        raw_expr_field = str(raw_fields.get("金額算式") or raw_fields.get("算式") or "").strip()
        for k, v in raw_fields.items():
            if v is None or str(v).strip() == "":
                continue
            if k in ("金額算式", "算式"):
                continue
            if k in ("原幣金額", "金額"):
                if isinstance(v, str):
                    try:
                        fields["原幣金額"] = float(v)
                    except ValueError:
                        try:
                            calc_val, disp, has_binop = evaluate_amount_expression(v)
                        except ValueError as exc:
                            return FastBookkeeperResult(status="clarify", intent="update_last", reply_text=f"金額格式有誤：{exc}", transcript=transcript, model=used_model)
                        fields["原幣金額"] = calc_val
                        if has_binop:
                            expr_display = disp
                else:
                    fields["原幣金額"] = float(v)
            elif k == "分類":
                fields["分類"] = resolve_category_input(str(v), original_category=None)
            elif k == "付款方式":
                norm_pay = normalize_payment_method(str(v))
                canonical = set(_get_canonical_methods())
                if canonical and norm_pay not in canonical:
                    return FastBookkeeperResult(status="clarify", intent="update_last", reply_text=f"無效付款方式：{v}", transcript=transcript, model=used_model)
                fields["付款方式"] = norm_pay
            elif k == "必要性":
                if not is_allowed_necessity(str(v)):
                    return FastBookkeeperResult(status="clarify", intent="update_last", reply_text=f"無效必要性：{v}", transcript=transcript, model=used_model)
                fields["必要性"] = normalize_necessity(str(v), tx_type="支出")
            elif k in ("品項", "日期", "專案", "明細說明", "附註"):
                fields[k] = str(v).strip()

        if raw_expr_field:
            try:
                calc_val, disp, has_binop = evaluate_amount_expression(raw_expr_field)
            except ValueError as exc:
                return FastBookkeeperResult(status="clarify", intent="update_last", reply_text=f"金額算式格式有誤：{exc}", transcript=transcript, model=used_model)
            fields["原幣金額"] = calc_val
            if has_binop:
                expr_display = disp

        if expr_display:
            fields["明細說明"] = _merge_expression_into_detail(str(fields.get("明細說明") or ""), expr_display)

        if not fields:
            return FastBookkeeperResult(status="clarify", intent="update_last", reply_text="沒有可更新的有效欄位。", transcript=transcript, model=used_model)
        if dry_run:
            return FastBookkeeperResult(status="ok", intent="update_last", reply_text=f"🧪 [預覽] 更新上一筆：{json.dumps(fields, ensure_ascii=False)}", transcript=transcript, model=used_model)

        from app.line.update import handle_update_last_entry

        msg = handle_update_last_entry(user_id, fields, raw_message=transcript or str(fields))
        ok = str(msg).startswith("✅")
        if ok:
            try:
                LocalLedger().sync_from_notion(full=False)
            except Exception:
                pass
        return FastBookkeeperResult(
            status="ok" if ok else "error",
            intent="update_last",
            reply_text=str(msg),
            transcript=transcript,
            model=used_model,
            data={"fields": fields},
        )

    def _exec_report(
        self,
        parsed: dict[str, Any],
        *,
        transcript: str,
        used_model: str,
    ) -> FastBookkeeperResult:
        ledger = LocalLedger()
        try:
            ledger.sync_from_notion(full=False)
        except Exception as exc:
            logger.warning("Incremental sync skipped during report: %s", exc)

        now = datetime.now(TAIPEI_TZ)
        mode = str(parsed.get("mode") or "monthly").strip().lower()
        scope = str(parsed.get("scope") or "personal").strip().lower()
        want_chart = bool(parsed.get("want_chart", True))

        if mode == "weekly":
            days = max(1, int(parsed.get("days") or 7))
            end_dt = now.date()
            start_dt = end_dt - timedelta(days=days - 1)
            prev_end = start_dt - timedelta(days=1)
            prev_start = prev_end - timedelta(days=days - 1)
            summary = ledger.get_period_summary(
                start_date=start_dt.strftime("%Y-%m-%d"),
                end_date=end_dt.strftime("%Y-%m-%d"),
                label=f"近 {days} 日",
                compare_start=prev_start.strftime("%Y-%m-%d"),
                compare_end=prev_end.strftime("%Y-%m-%d"),
                elapsed_days=days,
                scope=scope,
            )
            end_month = end_dt.strftime("%Y-%m")
            slug = f"quick-weekly-{scope}-{end_dt.strftime('%Y-%m-%d')}"
        else:
            month = str(parsed.get("month") or now.strftime("%Y-%m")).strip()
            summary = ledger.get_monthly_summary(month, scope=scope)
            end_month = month
            slug = f"quick-{scope}-{month}"

        img_path: str | None = None
        if want_chart:
            trend = ledger.get_monthly_trend(end_month=end_month, months=6, scope=scope)
            rendered = render_report_png(summary, trend, _REPO_ROOT / "reports" / f"{slug}.png")
            img_path = str(rendered)

        return FastBookkeeperResult(
            status="ok",
            intent="report",
            reply_text=format_telegram_summary(summary),
            transcript=transcript,
            model=used_model,
            image_path=img_path,
            data={"scope": scope, "total_expense": summary.get("total_expense")},
        )

    def _exec_advance_status(self, *, transcript: str, used_model: str) -> FastBookkeeperResult:
        ledger = LocalLedger()
        try:
            ledger.sync_from_notion(full=False)
        except Exception:
            pass
        adv = ledger.get_advance_summary(scope="personal")
        lines = [
            f"🧾 待收回代墊合計：NT${adv['total_receivable']:,}",
            f"💸 待支付款項合計：NT${adv['total_payable']:,}",
        ]
        if adv["receivables"]:
            lines.append("")
            lines.append("【待收回專案明細】")
            for r in adv["receivables"]:
                bal = r["balance"]
                badge = "（已歸零可結清）" if bal == 0 else (f"（溢收 NT${abs(bal):,}）" if bal < 0 else "")
                lines.append(
                    f"• {r['project']}：餘 NT${bal:,}{badge}\n"
                    f"  墊出 NT${r['paid_out']:,}｜已收 NT${r['repaid']:,}（{r['count']} 筆）"
                )
        else:
            lines.append("\n🎉 目前沒有未結清的待收回代墊。")
        return FastBookkeeperResult(
            status="ok",
            intent="advance_status",
            reply_text="\n".join(lines),
            transcript=transcript,
            model=used_model,
            data=adv,
        )

    def _exec_advance_settle(
        self,
        parsed: dict[str, Any],
        *,
        user_id: str,
        transcript: str,
        used_model: str,
        dry_run: bool,
    ) -> FastBookkeeperResult:
        raw_proj = str(parsed.get("project") or "").strip()
        if not raw_proj:
            raw_proj = LockService(user_id).get_project_lock() or ""
        if not raw_proj:
            return FastBookkeeperResult(
                status="clarify",
                intent="advance_settle",
                reply_text="請問要結清哪一個專案的代墊？（可先打 /advances 查看清單）",
                transcript=transcript,
                model=used_model,
            )

        opts, _ = get_project_options(KVStore(), force_refresh=False)
        resolved = resolve_best_project(raw_proj, opts or [], today=datetime.now(TAIPEI_TZ).date()) or raw_proj
        if dry_run:
            return FastBookkeeperResult(
                status="ok",
                intent="advance_settle",
                reply_text=f"🧪 [預覽] 將檢查並結清專案「{resolved}」的代墊紀錄。",
                transcript=transcript,
                model=used_model,
                data={"project": resolved},
            )

        res = LocalLedger().settle_project_advances(resolved, force=False)
        return FastBookkeeperResult(
            status="ok" if res.get("status") in ("ok", "needs_confirm", "empty") else "error",
            intent="advance_settle",
            reply_text=str(res.get("message") or ""),
            transcript=transcript,
            model=used_model,
            data=res,
        )

    @staticmethod
    def _format_entry_amount(e: BookkeepingEntry) -> str:
        if e.原幣別 != "TWD":
            return f"{e.原幣別} {e.原幣金額:g}"
        val = float(e.原幣金額)
        if val.is_integer():
            return f"NT${int(round(val)):,}"
        return f"NT${val:,.2f}".rstrip("0").rstrip(".")

    @staticmethod
    def _format_created_reply(
        entries: list[BookkeepingEntry],
        *,
        transcript: str = "",
        dry_run: bool = False,
    ) -> str:
        lines: list[str] = []
        if transcript:
            lines.append(f"🎙️ 「{transcript}」")
        header = "🧪 [預覽未入帳]" if dry_run else "✅ 已記帳"
        if len(entries) == 1:
            e = entries[0]
            amt_s = FastBookkeeper._format_entry_amount(e)
            detail_s = f"（{e.明細說明}）" if e.明細說明 and len(e.明細說明) <= 40 else ""
            lines.append(f"{header}｜{e.品項} {amt_s}{detail_s}｜{e.付款方式}")
            meta = [e.分類]
            if e.必要性 and e.必要性 != "N/A":
                meta.append(e.必要性)
            if e.專案 and e.專案 != "日常":
                meta.append(f"專案:{e.專案}")
            if e.代墊狀態 and e.代墊狀態 != "無":
                who = f":{e.收款支付對象}" if e.收款支付對象 else ""
                meta.append(f"{e.代墊狀態}{who}")
            if e.明細說明 and len(e.明細說明) > 40:
                meta.append(e.明細說明)
            lines.append(" · ".join(meta) + f"（{e.日期}）")
        else:
            total = sum(round((e.原幣金額 or 0) * (e.匯率 or 1.0)) for e in entries if e.交易類型 == "支出")
            lines.append(f"{header}（共 {len(entries)} 筆" + (f"，支出合計 NT${total:,}" if total else "") + "）")
            for e in entries:
                amt_s = FastBookkeeper._format_entry_amount(e)
                detail_s = f"（{e.明細說明}）" if e.明細說明 and len(e.明細說明) <= 30 else ""
                proj_s = f" [{e.專案}]" if e.專案 and e.專案 != "日常" else ""
                nec_s = f"·{e.必要性}" if e.必要性 and e.必要性 != "N/A" else ""
                adv_s = f" [{e.代墊狀態}{(':' + e.收款支付對象) if e.收款支付對象 else ''}]" if e.代墊狀態 and e.代墊狀態 != "無" else ""
                lines.append(f"• {e.品項} {amt_s}{detail_s}｜{e.付款方式}｜{e.分類}{nec_s}{proj_s}{adv_s}")
        return "\n".join(lines)
