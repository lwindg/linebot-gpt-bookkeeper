# -*- coding: utf-8 -*-
"""High-DPI PNG visual financial report renderer (Pillow) & Telegram text formatter."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

# Palette (modern slate dark theme — legible on both mobile dark/light Telegram)
BG_COLOR = "#0F172A"
CARD_BG = "#1E293B"
CARD_BORDER = "#334155"
TEXT_PRIMARY = "#F8FAFC"
TEXT_SECONDARY = "#94A3B8"
TEXT_MUTED = "#64748B"
TRACK_BG = "#0F172A"
GRID_COLOR = "#293548"

ACCENT_PALETTE = [
    "#38BDF8",  # sky
    "#34D399",  # emerald
    "#FBBF24",  # amber
    "#A78BFA",  # violet
    "#FB7185",  # rose
    "#2DD4BF",  # teal
    "#FB923C",  # orange
    "#818CF8",  # indigo
]

NECESSITY_COLORS = {
    "必要日常支出": "#10B981",
    "想吃想買但合理": "#38BDF8",
    "療癒性支出": "#A78BFA",
    "衝動購物（提醒）": "#FB7185",
    "N/A": "#64748B",
    "未分類": "#64748B",
}

FONT_CANDIDATES_BOLD = [
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
]

FONT_CANDIDATES_REGULAR = [
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
]


def _load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = FONT_CANDIDATES_BOLD if bold else FONT_CANDIDATES_REGULAR
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _fmt_ntd(value: float | int) -> str:
    v = round(float(value or 0))
    return f"NT${v:,}"


def _fmt_short(value: float | int) -> str:
    v = float(value or 0)
    if abs(v) >= 10000:
        return f"{v / 10000:.1f}萬"
    if abs(v) >= 1000:
        return f"{v / 1000:.1f}k"
    return f"{round(v):,}"


def _truncate(text: str, max_chars: int) -> str:
    s = str(text or "")
    if len(s) <= max_chars:
        return s
    return s[: max_chars - 1] + "…"


def _draw_card(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], radius: int = 18) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=CARD_BG, outline=CARD_BORDER, width=2)


def _draw_donut(
    canvas: Image.Image,
    center: tuple[int, int],
    outer_r: int,
    inner_r: int,
    slices: list[tuple[float, str]],
) -> None:
    """Draw a smooth supersampled donut chart onto canvas."""
    scale = 4
    size = (outer_r * 2 + 8) * scale
    tmp = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(tmp)
    pad = 4 * scale
    bbox = (pad, pad, size - pad, size - pad)

    total = sum(max(0.0, v) for v, _ in slices)
    if total <= 0:
        d.ellipse(bbox, fill=GRID_COLOR)
    else:
        angle = -90.0
        for val, color in slices:
            if val <= 0:
                continue
            sweep = (val / total) * 360.0
            d.pieslice(bbox, start=angle, end=angle + sweep, fill=color)
            angle += sweep

    # Punch inner hole with CARD_BG color
    hole_margin = (outer_r - inner_r) * scale
    inner_box = (pad + hole_margin, pad + hole_margin, size - pad - hole_margin, size - pad - hole_margin)
    d.ellipse(inner_box, fill=CARD_BG)

    resized = tmp.resize((size // scale, size // scale), Image.Resampling.LANCZOS)
    top_left = (center[0] - resized.width // 2, center[1] - resized.height // 2)
    canvas.paste(resized, top_left, resized)


def render_report_png(
    summary: dict[str, Any],
    trend: list[dict[str, Any]],
    output_path: str | Path,
) -> Path:
    """Render a crisp 1600x1220 financial report infographic PNG."""
    W, H = 1600, 1220
    img = Image.new("RGB", (W, H), BG_COLOR)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(34, bold=True)
    f_subtitle = _load_font(19, bold=False)
    f_card_title = _load_font(22, bold=True)
    f_kpi_label = _load_font(18, bold=False)
    f_kpi_val = _load_font(34, bold=True)
    f_badge = _load_font(17, bold=True)
    f_body = _load_font(18, bold=False)
    f_body_b = _load_font(18, bold=True)
    f_small = _load_font(15, bold=False)

    # ------------------------------------------------------------------
    # Header
    # ------------------------------------------------------------------
    scope_label = summary.get("scope_label") or "個人財務"
    label = summary.get("label") or ""
    date_range = f"{summary.get('start_date', '')} ~ {summary.get('end_date', '')}"
    draw.text((44, 30), f"{scope_label}支出報表 · {label}", font=f_title, fill=TEXT_PRIMARY)
    sync_ts = str(summary.get("last_sync_at") or "")[:16].replace("T", " ")
    sub_text = f"統計區間：{date_range}" + (f"   |   資料同步：{sync_ts}" if sync_ts else "")
    draw.text((44, 78), sub_text, font=f_subtitle, fill=TEXT_SECONDARY)

    # ------------------------------------------------------------------
    # Row 1: 4 KPI Cards (y=120..256)
    # ------------------------------------------------------------------
    total_exp = summary.get("total_expense", 0)
    total_inc = summary.get("total_income", 0)
    net = summary.get("net", 0)
    daily_avg = summary.get("daily_avg", 0)
    elapsed_days = summary.get("elapsed_days", 1)
    exp_cnt = summary.get("expense_count", 0)
    mom_pct = summary.get("mom_pct")

    if mom_pct is None:
        mom_text = "無上期基準"
        mom_color = TEXT_SECONDARY
    elif mom_pct > 0:
        mom_text = f"▲ +{mom_pct:.1f}% vs 上期"
        mom_color = "#FB7185"
    elif mom_pct < 0:
        mom_text = f"▼ {mom_pct:.1f}% vs 上期"
        mom_color = "#34D399"
    else:
        mom_text = "持平 vs 上期"
        mom_color = TEXT_SECONDARY

    kpis = [
        ("總支出", _fmt_ntd(total_exp), mom_text, mom_color, "#38BDF8"),
        ("總收入", _fmt_ntd(total_inc), f"淨結餘：{_fmt_ntd(net)}", "#34D399" if net >= 0 else "#FB7185", "#10B981"),
        ("日均支出", _fmt_ntd(daily_avg), f"累計 {elapsed_days} 天", TEXT_SECONDARY, "#FBBF24"),
        ("支出筆數", f"{exp_cnt} 筆", f"總紀錄 {summary.get('total_count', 0)} 筆", TEXT_SECONDARY, "#A78BFA"),
    ]
    card_w = 362
    gap = 24
    for idx, (k_label, k_val, k_sub, k_sub_color, bar_color) in enumerate(kpis):
        x0 = 40 + idx * (card_w + gap)
        x1 = x0 + card_w
        _draw_card(draw, (x0, 120, x1, 256))
        draw.rounded_rectangle((x0 + 18, 138, x0 + 24, 238), radius=3, fill=bar_color)
        draw.text((x0 + 38, 138), k_label, font=f_kpi_label, fill=TEXT_SECONDARY)
        draw.text((x0 + 38, 168), k_val, font=f_kpi_val, fill=TEXT_PRIMARY)
        draw.text((x0 + 38, 218), k_sub, font=f_badge, fill=k_sub_color)

    # ------------------------------------------------------------------
    # Row 2 Left: Category L2 Horizontal Bars (x=40..940, y=278..726)
    # ------------------------------------------------------------------
    _draw_card(draw, (40, 278, 940, 726))
    draw.text((66, 300), "支出分類排行（中類 Top 8）", font=f_card_title, fill=TEXT_PRIMARY)

    cats = [c for c in (summary.get("by_category_l2") or []) if c.get("amount", 0) > 0][:8]
    if not cats:
        draw.text((66, 380), "此區間尚無支出紀錄", font=f_body, fill=TEXT_MUTED)
    else:
        max_amt = max(c["amount"] for c in cats) or 1
        bar_x0 = 260
        bar_x1 = 740
        row_h = 46
        for i, c in enumerate(cats):
            y = 348 + i * row_h
            color = ACCENT_PALETTE[i % len(ACCENT_PALETTE)]
            name = _truncate(c["name"], 11)
            draw.text((66, y + 6), name, font=f_body, fill=TEXT_PRIMARY)
            # Track
            draw.rounded_rectangle((bar_x0, y + 8, bar_x1, y + 28), radius=8, fill=TRACK_BG)
            fill_w = max(14, int((c["amount"] / max_amt) * (bar_x1 - bar_x0)))
            draw.rounded_rectangle((bar_x0, y + 8, bar_x0 + fill_w, y + 28), radius=8, fill=color)
            val_str = f"{_fmt_ntd(c['amount'])} ({c['pct']:.0f}%)"
            draw.text((bar_x1 + 14, y + 6), val_str, font=f_body_b, fill=TEXT_PRIMARY)

    # ------------------------------------------------------------------
    # Row 2 Right: Necessity Donut + Legend (x=964..1560, y=278..726)
    # ------------------------------------------------------------------
    _draw_card(draw, (964, 278, 1560, 726))
    draw.text((990, 300), "消費必要性結構", font=f_card_title, fill=TEXT_PRIMARY)

    necs = [n for n in (summary.get("by_necessity") or []) if n.get("amount", 0) > 0]
    donut_slices = [(float(n["amount"]), NECESSITY_COLORS.get(n["name"], "#64748B")) for n in necs]
    donut_center = (1110, 505)
    _draw_donut(img, donut_center, outer_r=112, inner_r=66, slices=donut_slices)
    # Center label
    center_title = "總支出"
    center_val = _fmt_short(total_exp)
    w1 = draw.textlength(center_title, font=f_small)
    w2 = draw.textlength(center_val, font=f_card_title)
    draw.text((donut_center[0] - w1 / 2, donut_center[1] - 24), center_title, font=f_small, fill=TEXT_SECONDARY)
    draw.text((donut_center[0] - w2 / 2, donut_center[1] - 2), center_val, font=f_card_title, fill=TEXT_PRIMARY)

    # Legend on the right of donut
    leg_x = 1252
    for i, n in enumerate(necs[:6]):
        y = 370 + i * 56
        col = NECESSITY_COLORS.get(n["name"], "#64748B")
        draw.rounded_rectangle((leg_x, y + 4, leg_x + 16, y + 20), radius=4, fill=col)
        draw.text((leg_x + 26, y), _truncate(n["name"], 10), font=f_body_b, fill=TEXT_PRIMARY)
        draw.text((leg_x + 26, y + 24), f"{_fmt_ntd(n['amount'])}  ·  {n['pct']:.1f}%", font=f_small, fill=TEXT_SECONDARY)

    # ------------------------------------------------------------------
    # Row 3 Left: 6-Month Spending Trend (x=40..940, y=748..1180)
    # ------------------------------------------------------------------
    _draw_card(draw, (40, 748, 940, 1180))
    draw.text((66, 770), "近 6 個月支出趨勢", font=f_card_title, fill=TEXT_PRIMARY)

    chart_left, chart_right = 110, 900
    chart_top, chart_bottom = 835, 1110
    chart_h = chart_bottom - chart_top
    max_t = max((t.get("expense", 0) for t in trend), default=0)
    y_max = max(1000, int(math.ceil(max_t / 5000.0) * 5000)) if max_t > 0 else 10000

    # Grid lines
    for step in range(4):
        frac = step / 3.0
        gy = int(chart_bottom - frac * chart_h)
        draw.line((chart_left, gy, chart_right, gy), fill=GRID_COLOR, width=1)
        tick_val = _fmt_short(y_max * frac)
        tw = draw.textlength(tick_val, font=f_small)
        draw.text((chart_left - tw - 10, gy - 9), tick_val, font=f_small, fill=TEXT_MUTED)

    active_ym = summary.get("year_month") or ""
    n_bars = max(1, len(trend))
    slot_w = (chart_right - chart_left) / n_bars
    bar_w = min(74, int(slot_w * 0.52))

    for i, t in enumerate(trend):
        exp_val = max(0, t.get("expense", 0))
        cx = int(chart_left + slot_w * (i + 0.5))
        bh = int((exp_val / y_max) * chart_h) if y_max > 0 else 0
        bh = max(4 if exp_val > 0 else 0, bh)
        x0 = cx - bar_w // 2
        x1 = cx + bar_w // 2
        y0 = chart_bottom - bh
        is_active = t.get("year_month") == active_ym or (not active_ym and i == len(trend) - 1)
        fill_col = "#38BDF8" if is_active else "#475569"
        if bh > 0:
            draw.rounded_rectangle((x0, y0, x1, chart_bottom), radius=8, fill=fill_col)

        val_lbl = _fmt_short(exp_val)
        vw = draw.textlength(val_lbl, font=f_small)
        draw.text((cx - vw / 2, max(chart_top - 24, y0 - 24)), val_lbl, font=f_small, fill=TEXT_PRIMARY if is_active else TEXT_SECONDARY)

        ym_lbl = str(t.get("year_month", ""))[2:]  # e.g. 26-11
        mw = draw.textlength(ym_lbl, font=f_small)
        draw.text((cx - mw / 2, chart_bottom + 12), ym_lbl, font=f_small, fill=TEXT_PRIMARY if is_active else TEXT_SECONDARY)

    # ------------------------------------------------------------------
    # Row 3 Right: Payment Methods + Top 3 Large Expenses (x=964..1560, y=748..1180)
    # ------------------------------------------------------------------
    _draw_card(draw, (964, 748, 1560, 1180))
    draw.text((990, 770), "付款方式 Top 5", font=f_card_title, fill=TEXT_PRIMARY)

    pays = [p for p in (summary.get("by_payment") or []) if p.get("amount", 0) > 0][:5]
    if pays:
        max_p = max(p["amount"] for p in pays) or 1
        px0, px1 = 1135, 1395
        for i, p in enumerate(pays):
            y = 812 + i * 36
            draw.text((990, y + 2), _truncate(p["name"], 8), font=f_small, fill=TEXT_PRIMARY)
            draw.rounded_rectangle((px0, y + 4, px1, y + 20), radius=6, fill=TRACK_BG)
            fw = max(10, int((p["amount"] / max_p) * (px1 - px0)))
            draw.rounded_rectangle((px0, y + 4, px0 + fw, y + 20), radius=6, fill=ACCENT_PALETTE[(i + 2) % len(ACCENT_PALETTE)])
            draw.text((px1 + 10, y + 2), f"{_fmt_ntd(p['amount'])} ({p['pct']:.0f}%)", font=f_small, fill=TEXT_SECONDARY)
    else:
        draw.text((990, 820), "尚無資料", font=f_small, fill=TEXT_MUTED)

    # Divider + Top 3 Expenses
    draw.line((990, 1002, 1534, 1002), fill=GRID_COLOR, width=1)
    draw.text((990, 1016), "大額支出 Top 3", font=f_body_b, fill=TEXT_PRIMARY)
    tops = (summary.get("top_expenses") or [])[:3]
    for i, item in enumerate(tops):
        y = 1052 + i * 38
        d_short = str(item.get("date", ""))[5:]
        title = _truncate(str(item.get("item", "")), 14)
        cat = _truncate(str(item.get("category", "")), 10)
        draw.text((990, y), f"{d_short}  {title}", font=f_small, fill=TEXT_PRIMARY)
        draw.text((1260, y), cat, font=f_small, fill=TEXT_MUTED)
        amt_s = _fmt_ntd(item.get("twd_amount", 0))
        aw = draw.textlength(amt_s, font=f_body_b)
        draw.text((1534 - aw, y - 1), amt_s, font=f_body_b, fill="#FBBF24")

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(out), format="PNG", optimize=True)
    return out


def format_telegram_summary(summary: dict[str, Any]) -> str:
    """Format a concise, scannable Telegram summary caption."""
    scope_label = summary.get("scope_label") or "個人財務"
    lines = [
        f"📊 {scope_label}支出摘要｜{summary.get('label')} ({summary.get('start_date')} ~ {summary.get('end_date')})",
        f"• 總支出：{_fmt_ntd(summary.get('total_expense', 0))}（{summary.get('expense_count', 0)} 筆，日均 {_fmt_ntd(summary.get('daily_avg', 0))}）",
    ]
    mom = summary.get("mom_pct")
    prev_exp = summary.get("prev_expense")
    if mom is not None and prev_exp is not None:
        arrow = "📈 +" if mom > 0 else "📉 "
        lines.append(f"• 與上期相比：{arrow}{mom:.1f}%（上期 {_fmt_ntd(prev_exp)}）")
    if summary.get("total_income", 0) > 0:
        lines.append(f"• 總收入：{_fmt_ntd(summary.get('total_income', 0))}｜淨結餘：{_fmt_ntd(summary.get('net', 0))}")

    cats = [c for c in (summary.get("by_category_l2") or []) if c.get("amount", 0) > 0][:5]
    if cats:
        lines.append("")
        lines.append("🏷️ 前五大分類：")
        for c in cats:
            lines.append(f"  - {c['name']}：{_fmt_ntd(c['amount'])} ({c['pct']:.1f}%)")

    necs = [n for n in (summary.get("by_necessity") or []) if n.get("amount", 0) > 0]
    if necs:
        lines.append("")
        lines.append("🎯 消費必要性：")
        for n in necs:
            lines.append(f"  - {n['name']}：{_fmt_ntd(n['amount'])} ({n['pct']:.1f}%)")

    pays = [p for p in (summary.get("by_payment") or []) if p.get("amount", 0) > 0][:4]
    if pays:
        lines.append("")
        lines.append("💳 主要付款方式：")
        for p in pays:
            lines.append(f"  - {p['name']}：{_fmt_ntd(p['amount'])} ({p['pct']:.1f}%)")

    return "\n".join(lines)
