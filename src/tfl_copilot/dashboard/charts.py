"""Altair chart builders (pure functions: DataFrame in, chart out).

Design choices (from the dataviz skill):
  * magnitude = ONE hue, light to dark (sequential blue); one series = one colour
  * emphasis (orange / blue against gray) instead of a rainbow when one thing is the point
  * thin marks, hairline recessive grid, solid (never dashed) grid and axes
  * labels only where they help (extremes / line ends); every value is also in the tooltip and
    in the "Table view" expander under each chart
  * no dual axes; the heatmap shows 'closed / no data' as neutral gray, never as zero
"""

from __future__ import annotations

import altair as alt
import numpy as np
import pandas as pd

from . import theme as T

FONT = 'system-ui, -apple-system, "Segoe UI", sans-serif'


def style(chart: alt.Chart | alt.LayerChart, height: int | None = None) -> alt.Chart:
    c = chart.configure(background=T.SURFACE).configure_view(stroke=None).configure_axis(
        domainColor=T.BASELINE, tickColor=T.BASELINE, gridColor=T.GRID, gridDash=[],
        labelColor=T.INK_2, titleColor=T.INK_2, labelFont=FONT, titleFont=FONT,
        labelFontSize=11, titleFontSize=11, titleFontWeight="normal",
    ).configure_legend(labelColor=T.INK_2, titleColor=T.INK_2, labelFont=FONT, titleFont=FONT,
                       orient="top")
    c = c.configure_title(color=T.INK, font=FONT, fontSize=13, anchor="start")
    return c


def _seq_scale(vmax: float) -> alt.Scale:
    vmax = max(float(vmax), 1.0)
    return alt.Scale(domain=list(np.linspace(0, vmax, len(T.SEQ))), range=T.SEQ, clamp=True)


def bars_by_line(df: pd.DataFrame) -> alt.Chart:
    """Ranked horizontal bars: share of open time disrupted, one colour, extremes labelled."""
    d = df.dropna(subset=["pct_disrupted"]).copy()
    d["open_hours"] = (d["open_minutes"] / 60).round(1)
    d["label"] = ""
    if len(d):
        d.loc[d["pct_disrupted"].idxmax(), "label"] = "highest"
        d.loc[d["pct_disrupted"].idxmin(), "label"] = "lowest"
    order = d.sort_values("pct_disrupted", ascending=False)["line_name"].tolist()
    base = alt.Chart(d).encode(
        y=alt.Y("line_name:N", sort=order, title=None, axis=alt.Axis(ticks=False, domain=False)),
        tooltip=[alt.Tooltip("line_name:N", title="Line"),
                 alt.Tooltip("pct_disrupted:Q", title="% of open time disrupted", format=".1f"),
                 alt.Tooltip("open_hours:Q", title="Open hours observed", format=",.1f"),
                 alt.Tooltip("n_days:Q", title="Days")])
    bars = base.mark_bar(color=T.BLUE, cornerRadiusEnd=4, height=14).encode(
        x=alt.X("pct_disrupted:Q", title="% of open time disrupted",
                axis=alt.Axis(grid=True, format=".0f")))
    text = base.transform_filter("datum.label != ''").mark_text(
        align="left", dx=6, color=T.INK, fontSize=11).encode(
        x="pct_disrupted:Q",
        text=alt.Text("pct_disrupted:Q", format=".1f"))
    return style(alt.layer(bars, text).properties(height=max(120, 24 * len(d))))


def heatmap(df: pd.DataFrame, line_order: list[str]) -> alt.Chart:
    """Line x London hour. Gray = closed or no observation (NOT zero disruption)."""
    d = df.copy()
    d["open_hours"] = (d["open_minutes"] / 60).round(1)
    vmax = float(d["pct_disrupted"].quantile(0.98)) if d["pct_disrupted"].notna().any() else 1.0
    base = alt.Chart(d).encode(
        x=alt.X("local_hour:O", title="Hour of day (London time)",
                axis=alt.Axis(labelAngle=0, grid=False)),
        y=alt.Y("line_name:N", sort=line_order, title=None,
                axis=alt.Axis(ticks=False, domain=False, grid=False)))
    gray = base.transform_filter("!isValid(datum.pct_disrupted)").transform_calculate(
        note="'closed / no open minutes observed'").mark_rect(
        color=T.NEUTRAL, stroke=T.SURFACE, strokeWidth=2).encode(
        tooltip=[alt.Tooltip("line_name:N", title="Line"),
                 alt.Tooltip("local_hour:O", title="Hour"),
                 alt.Tooltip("note:N", title="Note")])
    hot = base.transform_filter("isValid(datum.pct_disrupted)").mark_rect(
        stroke=T.SURFACE, strokeWidth=2).encode(
        color=alt.Color("pct_disrupted:Q", scale=_seq_scale(vmax),
                        legend=alt.Legend(title="% of open time disrupted", orient="top",
                                          gradientLength=220, format=".0f")),
        tooltip=[alt.Tooltip("line_name:N", title="Line"),
                 alt.Tooltip("local_hour:O", title="Hour"),
                 alt.Tooltip("pct_disrupted:Q", title="% disrupted", format=".1f"),
                 alt.Tooltip("open_hours:Q", title="Open hours observed"),
                 alt.Tooltip("n_days:Q", title="Days")])
    return style(alt.layer(gray, hot).properties(height=max(160, 22 * len(line_order))))


def trend(df: pd.DataFrame, line_name: str) -> alt.Chart:
    """Selected line (blue) against the network (gray) - emphasis, one axis."""
    long = pd.concat([
        df[["local_date", "line_pct"]].rename(columns={"line_pct": "pct"}).assign(series=line_name),
        df[["local_date", "network_pct"]].rename(columns={"network_pct": "pct"})
        .assign(series="Whole network"),
    ])
    colors = alt.Scale(domain=[line_name, "Whole network"], range=[T.BLUE, T.GRAY])
    nearest = alt.selection_point(nearest=True, on="mouseover", fields=["local_date"],
                                  empty=False)
    base = alt.Chart(long).encode(
        x=alt.X("local_date:T", title=None, axis=alt.Axis(format="%d %b", grid=False)),
        y=alt.Y("pct:Q", title="% of open time disrupted", scale=alt.Scale(zero=True)),
        color=alt.Color("series:N", scale=colors, legend=alt.Legend(title=None)))
    lines = base.mark_line(strokeWidth=2)
    hover = alt.Chart(long).mark_point(size=60, opacity=0).encode(
        x="local_date:T", y="pct:Q").add_params(nearest)
    points = base.mark_point(
        size=60, filled=True, stroke=T.SURFACE, strokeWidth=2).transform_filter(
        nearest)
    rule = alt.Chart(long).mark_rule(color=T.BASELINE).encode(
        x="local_date:T",
        tooltip=[alt.Tooltip("local_date:T", title="Date", format="%a %d %b"),
                 alt.Tooltip("series:N", title="Series"),
                 alt.Tooltip("pct:Q", title="% disrupted", format=".1f")]
    ).transform_filter(nearest)
    return style(alt.layer(lines, hover, points, rule).properties(height=260))


def events_timeline(df: pd.DataFrame) -> alt.Chart:
    d = df.copy()
    d["end_london"] = d["end_utc"] + (d["start_london"] - d["start_utc"])
    # keep very short events visible: draw at least 30 minutes wide (tooltip shows the truth)
    d["end_london"] = d[["end_london"]].assign(m=d["start_london"] + pd.Timedelta(minutes=30)
                                                ).max(axis=1)
    d["level"] = d["peak_disruption_level"].map({1: "1 minor", 2: "2 significant", 3: "3 severe"})
    scale = alt.Scale(domain=["1 minor", "2 significant", "3 severe"],
                      range=[T.LEVEL[1], T.LEVEL[2], T.LEVEL[3]])
    return style(alt.Chart(d).mark_bar(height=10, cornerRadius=3).encode(
        x=alt.X("start_london:T", title="London time", axis=alt.Axis(grid=True, format="%d %b")),
        x2="end_london:T",
        y=alt.Y("line_name:N", title=None, axis=alt.Axis(ticks=False, domain=False)),
        color=alt.Color("level:N", scale=scale, legend=alt.Legend(title="Peak level")),
        tooltip=[alt.Tooltip("line_name:N", title="Line"),
                 alt.Tooltip("start_london:T", title="Started", format="%a %d %b %H:%M"),
                 alt.Tooltip("duration_minutes:Q", title="Minutes observed", format=".0f"),
                 alt.Tooltip("worst_status:N", title="Worst status"),
                 alt.Tooltip("reason:N", title="Reason")]
    ).properties(height=max(160, 22 * d["line_name"].nunique())))


def coverage_bars(df: pd.DataFrame) -> alt.Chart:
    """% of each day observed. A gray column stands behind every day, so a day with little or no
    data is visibly empty instead of just missing; short periods also get the number on top."""
    d = df.copy()
    d["flag"] = np.where(d["coverage_pct"] < 99.9, "has gaps", "complete")
    d["whole_day"] = 100.0
    scale = alt.Scale(domain=["complete", "has gaps"], range=[T.BLUE, T.ORANGE])
    y_scale = alt.Scale(domain=[0, 108])  # room for the label above a full bar
    base = alt.Chart(d).encode(
        x=alt.X("local_date:T", title=None, axis=alt.Axis(format="%d %b", grid=False)),
        tooltip=[alt.Tooltip("local_date:T", title="Date", format="%a %d %b"),
                 alt.Tooltip("coverage_pct:Q", title="Coverage %", format=".1f"),
                 alt.Tooltip("n_status_polls:Q", title="Polls"),
                 alt.Tooltip("unobserved_minutes:Q", title="Unobserved min", format=".0f"),
                 alt.Tooltip("failed_status_calls:Q", title="Failed API calls")])
    behind = base.mark_bar(size=14, color=T.NEUTRAL).encode(
        y=alt.Y("whole_day:Q", title="% of the day observed", scale=y_scale,
                axis=alt.Axis(values=[0, 25, 50, 75, 100], domain=False)))
    bars = base.mark_bar(cornerRadiusEnd=3, size=14).encode(
        y=alt.Y("coverage_pct:Q", scale=y_scale),
        color=alt.Color("flag:N", scale=scale, legend=alt.Legend(title=None)))
    layers = [behind, bars]
    if len(d) <= 31:
        layers.append(base.mark_text(dy=-6, fontSize=10, color=T.INK_2).encode(
            y=alt.Y("coverage_pct:Q", scale=y_scale),
            text=alt.Text("coverage_pct:Q", format=".0f")))
    return style(alt.layer(*layers).properties(height=220))


def service_line(df: pd.DataFrame) -> alt.Chart:
    return style(alt.Chart(df).mark_line(color=T.BLUE, strokeWidth=2, point=alt.OverlayMarkDef(
        color=T.BLUE, size=50, stroke=T.SURFACE, strokeWidth=2)).encode(
        x=alt.X("local_hour:Q", title="Hour of day (London time)",
                axis=alt.Axis(values=list(range(0, 24, 2)), grid=False)),
        y=alt.Y("avg_vehicles:Q", title="Avg vehicles with live predictions",
                scale=alt.Scale(zero=True)),
        tooltip=[alt.Tooltip("local_hour:Q", title="Hour"),
                 alt.Tooltip("avg_vehicles:Q", title="Avg vehicles", format=".1f"),
                 alt.Tooltip("n_arrival_polls:Q", title="Arrival polls")]
    ).properties(height=220))


def model_bars(metrics: dict[str, dict], chosen: str) -> alt.Chart:
    nice = {"baseline_prevalence": "Baseline: always the average rate",
            "baseline_line_hour_rate": "Baseline: line + hour + weekday rate",
            "baseline_recent_disruption_share": "Baseline: recent disruption share",
            "logistic_regression": "Logistic regression",
            "gradient_boosting": "Gradient boosting"}
    rows = [{"model": nice.get(k, k), "pr_auc": v["pr_auc"], "roc_auc": v["roc_auc"],
             "role": "chosen model" if k == chosen else
             ("baseline" if k.startswith("baseline") else "other model")}
            for k, v in metrics.items()]
    d = pd.DataFrame(rows).sort_values("pr_auc", ascending=False)
    scale = alt.Scale(domain=["chosen model", "other model", "baseline"],
                      range=[T.BLUE, "#9dc8f7", T.GRAY])
    base = alt.Chart(d).encode(y=alt.Y("model:N", sort=d["model"].tolist(), title=None,
                                      axis=alt.Axis(ticks=False, domain=False)))
    bars = base.mark_bar(cornerRadiusEnd=4, height=16).encode(
        x=alt.X("pr_auc:Q", title="PR-AUC on the held-out test period (higher is better)"),
        color=alt.Color("role:N", scale=scale, legend=alt.Legend(title=None)),
        tooltip=[alt.Tooltip("model:N"), alt.Tooltip("pr_auc:Q", format=".3f"),
                 alt.Tooltip("roc_auc:Q", format=".3f")])
    text = base.mark_text(align="left", dx=6, color=T.INK, fontSize=11).encode(
        x="pr_auc:Q", text=alt.Text("pr_auc:Q", format=".3f"))
    return style(alt.layer(bars, text).properties(height=190))
