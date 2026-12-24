"""Colours and CSS. Palette values come from the dataviz skill's validated reference palette
(light mode). One categorical hue per chart (blue), a one-hue sequential ramp for magnitude,
and the fixed status palette - always paired with an icon and a text label."""

from __future__ import annotations

# surfaces / ink
PAGE = "#f9f9f9"
SURFACE = "#ffffff"
INK = "#191919"
INK_2 = "#666666"
GRID = "#e7e7e7"
BASELINE = "#c2c2c2"
NEUTRAL = "#efefef"  # "nothing to show" (e.g. line closed)

# categorical slot 1 and the accent used for "look here" emphasis (slot 2)
BLUE = "#257de0"
ORANGE = "#f47230"
GRAY = "#b8b8b8"

# sequential blue, steps 100 -> 700 (light = low, dark = high)
SEQ = ["#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e"]
# ordinal ramp for disruption level 1/2/3 (starts at step 250 so level 1 still reads on white)
LEVEL = {1: "#84b9f3", 2: "#2370cd", 3: "#0e3d7e"}

# status palette (never themed). Each class gets an icon + label so colour never carries
# meaning alone.
STATUS = {
    "good": ("#0aac23", "✓", "Good service"),
    "info": ("#0aac23", "ⓘ", "Good service (info)"),
    "disrupted": ("#dc3c3d", "▲", "Disrupted"),
    "planned_closure": ("#fbb315", "◆", "Planned closure"),
    "closed": ("#9c9c9c", "●", "Closed (out of hours)"),
}

CSS = f"""
<style>
html, body, [class*="css"] {{ font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }}
.block-container {{ padding-top: 1.6rem; max-width: 1280px; }}
h1, h2, h3 {{ letter-spacing: -0.01em; color: {INK}; }}
.hero {{ padding: 0.2rem 0 0.8rem 0; }}
.hero h1 {{ font-size: 2.0rem; margin: 0; font-weight: 650; }}
.hero p {{ color: {INK_2}; margin: 0.2rem 0 0 0; font-size: 1.02rem; }}
.banner {{ border-radius: 10px; padding: 0.7rem 1rem; margin: 0.4rem 0 1rem 0; font-size: 0.95rem;
  display: flex; gap: 0.6rem; align-items: center; }}
.banner.synthetic {{ background: #fff4e5; border: 1px solid #f2c27a; color: #5a3b00; }}
.banner.real {{ background: #eaf3fe; border: 1px solid #b6d5f8; color: #0e3d7e; }}
.banner.warn {{ background: #fdecec; border: 1px solid #f1b3b3; color: #6b1717; }}
.tile {{ background: {SURFACE}; border: 1px solid rgba(11,11,11,0.10); border-radius: 12px;
  padding: 0.9rem 1.1rem; height: 100%; }}
.tile .label {{ color: {INK_2}; font-size: 0.82rem; }}
.tile .value {{ font-size: 1.9rem; font-weight: 650; color: {INK}; line-height: 1.15; }}
.tile .sub {{ color: {INK_2}; font-size: 0.8rem; margin-top: 0.15rem; }}
.card {{ background: {SURFACE}; border: 1px solid rgba(11,11,11,0.10); border-radius: 12px;
  padding: 1rem 1.2rem; margin-bottom: 1rem; }}
.card h4 {{ margin: 0 0 0.2rem 0; font-size: 1.0rem; }}
.card .hint {{ color: {INK_2}; font-size: 0.85rem; margin-bottom: 0.4rem; }}
.grid {{ display: grid; gap: 0.6rem;
         grid-template-columns: repeat(auto-fill, minmax(215px, 1fr)); }}
.line {{ background: {SURFACE}; border: 1px solid rgba(11,11,11,0.10); border-radius: 10px;
  padding: 0.55rem 0.8rem; border-left-width: 5px; }}
.line .name {{ font-weight: 600; font-size: 0.93rem; color: {INK}; }}
.line .st {{ color: {INK_2}; font-size: 0.82rem; }}
.line .reason {{ color: {INK_2}; font-size: 0.75rem; margin-top: 0.2rem; }}
.pill {{ display: inline-block; padding: 0.1rem 0.55rem; border-radius: 999px; font-size: 0.78rem;
  background: {NEUTRAL}; color: {INK}; }}
.stTabs [data-baseweb="tab"] {{ font-weight: 600; }}
div[data-testid="stMetricValue"] {{ font-size: 1.6rem; }}
</style>
"""
