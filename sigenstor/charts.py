"""Pure Plotly figure builders and display formatting helpers."""
from typing import Any, Dict, List, Optional, Tuple

import plotly.graph_objects as go

from .analytics import MAX_INTEGRATION_GAP_SEC, _parse_stored_ts
from .config import GRID_STATUS_MAP, get_battery_capacity_kwh, load_config

CHART_FONT_FAMILY = "Inter, system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif"
CHART_GRID_COLOR = "rgba(148, 163, 184, 0.12)"
CHART_TEXT_COLOR = "#cbd5e1"
CHART_MUTED_COLOR = "#94a3b8"
CHART_HOVER = dict(
    bgcolor="#0f172a",
    bordercolor="#334155",
    font=dict(color="#f1f5f9", size=11, family=CHART_FONT_FAMILY),
)


def status_badge(status: Optional[int]) -> str:
    if status is None:
        return "❓ Unknown"
    label = GRID_STATUS_MAP.get(status, f"Status {status}")
    color = "🟢" if status == 0 else "🟠"
    return f"{color} {label}"


def format_kw(val: Optional[float]) -> str:
    """Format power value: always kW unit, 0.00 no sign, positive no +, negative with -."""
    if val is None:
        return "—"
    try:
        v = float(val)
        if abs(v) < 0.005:
            return "0.00 kW"
        return f"{v:.2f} kW"
    except (TypeError, ValueError):
        return "—"


def _empty_figure(title: str, message: str, height: int) -> go.Figure:
    fig = go.Figure()
    fig.add_annotation(
        text=message,
        x=0.5,
        y=0.5,
        xref="paper",
        yref="paper",
        showarrow=False,
        font=dict(color=CHART_MUTED_COLOR, size=13, family=CHART_FONT_FAMILY),
    )
    fig.update_layout(
        title=dict(text=title, x=0.0, xanchor="left", font=dict(size=14, color="#f1f5f9", family=CHART_FONT_FAMILY)),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        height=height,
        margin=dict(l=24, r=16, t=42, b=16),
        xaxis=dict(visible=False),
        yaxis=dict(visible=False),
    )
    return fig


def create_period_energy_chart(period_data: List[Tuple[str, Dict[str, Any]]], title: Optional[str] = None) -> go.Figure:
    """Grouped bar chart for energy flows (PV, Battery, Grid) with independent y-axis."""
    if title is None:
        title = "Energy by Period (kWh)"
    if not period_data:
        return _empty_figure(title, "Loading energy data…", height=230)

    labels = [item[0] for item in period_data]
    pv = [item[1].get("pv", 0.0) for item in period_data]
    bat = [item[1].get("battery_discharge", 0.0) for item in period_data]
    g_in = [item[1].get("grid_import", 0.0) for item in period_data]
    g_out = [item[1].get("grid_export", 0.0) for item in period_data]

    fig = go.Figure()
    fig.add_trace(go.Bar(
        x=labels, y=pv, name="PV",
        marker=dict(color="#f59e0b", cornerradius=4),
        hovertemplate="PV: <b>%{y:.2f} kWh</b><extra></extra>",
    ))
    fig.add_trace(go.Bar(
        x=labels, y=bat, name="Battery",
        marker=dict(color="#10b981", cornerradius=4),
        hovertemplate="Battery disch.: <b>%{y:.2f} kWh</b><extra></extra>",
    ))
    fig.add_trace(go.Bar(
        x=labels, y=g_in, name="Grid in",
        marker=dict(color="#3b82f6", cornerradius=4),
        hovertemplate="Grid import: <b>%{y:.2f} kWh</b><extra></extra>",
    ))
    fig.add_trace(go.Bar(
        x=labels, y=g_out, name="Grid out",
        marker=dict(color="#f43f5e", cornerradius=4),
        hovertemplate="Grid export: <b>%{y:.2f} kWh</b><extra></extra>",
    ))

    max_y = max(pv + bat + g_in + g_out + [0.0])
    yaxis_cfg: Dict[str, Any] = dict(
        gridcolor=CHART_GRID_COLOR,
        tickfont=dict(size=10, color=CHART_MUTED_COLOR),
        zerolinecolor=CHART_GRID_COLOR,
        rangemode="tozero",
    )
    if max_y <= 0.0:
        yaxis_cfg["range"] = [0, 1]

    fig.update_layout(
        barmode="group",
        title=dict(text=title, x=0.0, xanchor="left", font=dict(size=13, color="#e2e8f0", family=CHART_FONT_FAMILY)),
        yaxis_title="kWh",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=CHART_TEXT_COLOR, size=10, family=CHART_FONT_FAMILY),
        height=230,
        margin=dict(t=36, b=34, l=42, r=8),
        legend=dict(
            orientation="h", y=-0.22, x=0.5, xanchor="center",
            font=dict(size=10, color=CHART_MUTED_COLOR),
            bgcolor="rgba(0,0,0,0)",
        ),
        bargap=0.22,
        bargroupgap=0.08,
        xaxis=dict(gridcolor="rgba(0,0,0,0)", tickfont=dict(size=10, color=CHART_TEXT_COLOR), linecolor=CHART_GRID_COLOR),
        yaxis=yaxis_cfg,
        hoverlabel=CHART_HOVER,
    )
    return fig


def create_split_period_energy_charts(
    period_data: List[Tuple[str, Dict[str, Any]]]
) -> Tuple[go.Figure, go.Figure, go.Figure]:
    """Return 3 independent-scale figures: Today+Yesterday | Week+Month | Year."""
    if not period_data:
        return (
            create_period_energy_chart([], title="Today + Yesterday"),
            create_period_energy_chart([], title="Week + Month"),
            create_period_energy_chart([], title="Year"),
        )
    g1 = [it for it in period_data if it[0] in ("Today", "Yesterday")]
    g2 = [it for it in period_data if it[0] in ("Week (rolling)", "Month")]
    g3 = [it for it in period_data if it[0] == "Year"]
    return (
        create_period_energy_chart(g1, title="Today + Yesterday"),
        create_period_energy_chart(g2, title="Week + Month"),
        create_period_energy_chart(g3, title="Year"),
    )


def create_sankey_figure(pv: float, battery: float, grid: float, load: float) -> go.Figure:
    """Create horizontal energy flow bar chart from smoothed power values (kW)."""
    pv = pv or 0.0
    battery = battery or 0.0
    grid = grid or 0.0
    load = load or 0.0

    bat_label, bat_color = "Battery", "#64748b"
    if battery > 0.005:
        bat_label, bat_color = "Battery (ch)", "#06b6d4"
    elif battery < -0.005:
        bat_label, bat_color = "Battery (dis)", "#10b981"

    grid_label, grid_color = "Grid", "#3b82f6"
    if grid > 0.005:
        grid_label, grid_color = "Grid (imp)", "#3b82f6"
    elif grid < -0.005:
        grid_label, grid_color = "Grid (exp)", "#8b5cf6"

    display_names = ["PV", bat_label, "House Load", grid_label]
    vals = [pv, battery, load, grid]
    cols = ["#f59e0b", bat_color, "#f97316", grid_color]
    max_abs = max(1.0, max((abs(v) for v in vals), default=1.0))

    names_rev = list(reversed(display_names))
    vals_rev = list(reversed(vals))
    cols_rev = list(reversed(cols))
    texts_rev = [("0.00 kW" if abs(v) < 0.005 else f"{v:.2f} kW") for v in vals_rev]

    fig = go.Figure(go.Bar(
        x=[abs(v) for v in vals_rev],
        y=names_rev,
        orientation="h",
        marker=dict(color=cols_rev, cornerradius=6, line=dict(width=0)),
        text=texts_rev,
        textposition="outside",
        cliponaxis=False,
        textfont=dict(size=13, color="#e2e8f0", family=CHART_FONT_FAMILY),
        hovertemplate="%{y}: <b>%{text}</b><extra></extra>",
    ))

    fig.update_layout(
        xaxis=dict(
            title=dict(text="Power |kW|", font=dict(size=11, color=CHART_MUTED_COLOR)),
            range=[0, max_abs * 1.24],
            showgrid=True,
            gridcolor=CHART_GRID_COLOR,
            zeroline=True,
            zerolinecolor="rgba(148, 163, 184, 0.28)",
            tickfont=dict(size=11, color=CHART_MUTED_COLOR),
        ),
        yaxis=dict(
            automargin=True,
            tickfont=dict(size=13, color="#e2e8f0", family=CHART_FONT_FAMILY),
            ticksuffix="   ",
            showgrid=False,
        ),
        height=230,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=CHART_TEXT_COLOR, size=12, family=CHART_FONT_FAMILY),
        showlegend=False,
        bargap=0.32,
        margin=dict(l=16, r=56, t=8, b=36),
        hoverlabel=CHART_HOVER,
    )
    return fig


def make_soc_gauge(soc_val: float) -> go.Figure:
    capacity = get_battery_capacity_kwh()
    soc = max(0.0, min(100.0, float(soc_val or 0.0)))
    kwh = soc * capacity / 100.0

    if soc < 20:
        bar_color = "#ef4444"
    elif soc < 50:
        bar_color = "#f59e0b"
    else:
        bar_color = "#10b981"

    fig = go.Figure(go.Indicator(
        mode="gauge",
        value=soc,
        gauge={
            "axis": {
                "range": [0, 100],
                "tickwidth": 1,
                "tickcolor": "#475569",
                "tickfont": {"size": 10, "color": CHART_MUTED_COLOR},
                "dtick": 20,
            },
            "bar": {"color": bar_color, "thickness": 0.72},
            "bgcolor": "rgba(148, 163, 184, 0.12)",
            "borderwidth": 0,
            "steps": [
                {"range": [0, 20], "color": "rgba(239, 68, 68, 0.14)"},
                {"range": [20, 50], "color": "rgba(245, 158, 11, 0.12)"},
                {"range": [50, 100], "color": "rgba(16, 185, 129, 0.10)"},
            ],
            "threshold": {
                "line": {"color": "#f8fafc", "width": 2.5},
                "thickness": 0.85,
                "value": soc,
            },
        },
    ))

    fig.add_annotation(
        x=0.5, y=0.31,
        text=f"{kwh:.1f} kWh",
        font=dict(size=15, color="#94a3b8", family=CHART_FONT_FAMILY),
        showarrow=False, xanchor="center", yanchor="middle",
    )
    fig.add_annotation(
        x=0.5, y=0.10,
        text=f"<b>{soc:.1f}%</b>",
        font=dict(size=30, color="#f8fafc", family=CHART_FONT_FAMILY),
        showarrow=False, xanchor="center", yanchor="middle",
    )

    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font={"color": CHART_TEXT_COLOR, "family": CHART_FONT_FAMILY},
        height=215,
        margin=dict(t=24, b=8, l=24, r=24),
    )
    return fig


def make_mix_donut(pv_p: Optional[float], bat_p: Optional[float], grid_p: Optional[float], load_p: Optional[float]) -> go.Figure:
    raw_load = max(0.0, float(load_p or 0.0))
    load = max(0.01, raw_load)
    pv_c = max(0.0, min(float(pv_p or 0.0), load))
    bat_c = max(0.0, min(-float(bat_p or 0.0), load - pv_c))
    grid_c = max(0.0, load - pv_c - bat_c)
    vals = [pv_c, bat_c, grid_c]
    labels = ["PV direct", "Battery discharge", "Grid import"]
    colors = ["#f59e0b", "#10b981", "#3b82f6"]
    total = sum(vals)
    if total < 0.01:
        vals = [0.0, 0.0, 1.0]
        total = 1.0

    pct_texts = [f"{(v / total * 100):.0f}%" if (v / total * 100) >= 4.0 else "" for v in vals]

    fig = go.Figure(go.Pie(
        labels=labels,
        values=vals,
        hole=0.66,
        marker=dict(colors=colors, line=dict(color="#111827", width=2)),
        text=pct_texts,
        textinfo="text",
        textposition="inside",
        textfont=dict(size=12, color="#f8fafc", family=CHART_FONT_FAMILY),
        hovertemplate="%{label}: <b>%{percent}</b> (%{value:.2f} kW)<extra></extra>",
        sort=False,
    ))
    fig.add_annotation(
        x=0.5, y=0.55,
        text=f"<b>{raw_load:.2f} kW</b>",
        font=dict(size=17, color="#f8fafc", family=CHART_FONT_FAMILY),
        showarrow=False, xanchor="center", yanchor="middle",
    )
    fig.add_annotation(
        x=0.5, y=0.40,
        text="Load",
        font=dict(size=11, color=CHART_MUTED_COLOR, family=CHART_FONT_FAMILY),
        showarrow=False, xanchor="center", yanchor="middle",
    )
    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font={"color": CHART_TEXT_COLOR, "size": 11, "family": CHART_FONT_FAMILY},
        height=215,
        margin=dict(t=12, b=36, l=12, r=12),
        showlegend=True,
        legend=dict(
            orientation="h", y=-0.08, x=0.5, xanchor="center",
            font=dict(size=11, color=CHART_TEXT_COLOR),
            bgcolor="rgba(0,0,0,0)",
        ),
        hoverlabel=CHART_HOVER,
    )
    return fig


def create_power_chart(
    rows: List[Dict[str, Any]], title: str = "Power over time", visible: Optional[Dict[str, bool]] = None
) -> go.Figure:
    if not rows:
        return _empty_figure(title, "No data available for this range", height=340)

    if visible is None:
        cfg = load_config()
        visible = cfg.get("power_visible", {"PV": True, "Battery": True, "Grid": True, "Load": True}).copy()

    ts = [_parse_stored_ts(r["timestamp"]).astimezone() for r in rows]
    pv = [r.get("pv_power") or 0 for r in rows]
    bat = [r.get("battery_power") or 0 for r in rows]
    grid = [r.get("grid_power") or 0 for r in rows]
    load = [r.get("load_power") or 0 for r in rows]

    trace_cls = go.Scattergl if len(rows) > 3000 else go.Scatter
    fig = go.Figure()

    def vis(name: str):
        return True if visible.get(name, True) else "legendonly"

    fig.add_trace(trace_cls(x=ts, y=pv, name="PV", line=dict(color="#f59e0b", width=2.2), visible=vis("PV"), hovertemplate="PV: %{y:.3f} kW<extra></extra>"))
    fig.add_trace(trace_cls(x=ts, y=bat, name="Battery", line=dict(color="#10b981", width=2.2), visible=vis("Battery"), hovertemplate="Battery: %{y:.3f} kW<extra></extra>"))
    fig.add_trace(trace_cls(x=ts, y=grid, name="Grid", line=dict(color="#38bdf8", width=2.2), visible=vis("Grid"), hovertemplate="Grid: %{y:.3f} kW<extra></extra>"))
    fig.add_trace(trace_cls(x=ts, y=load, name="Load", line=dict(color="#fb923c", width=2.2), visible=vis("Load"), hovertemplate="Load: %{y:.3f} kW<extra></extra>"))

    fig.update_layout(
        title=dict(text=title, x=0.0, xanchor="left", font=dict(size=15, color="#f1f5f9", family=CHART_FONT_FAMILY)),
        xaxis_title="",
        yaxis_title="Power (kW)",
        hovermode="x unified",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=CHART_TEXT_COLOR, family=CHART_FONT_FAMILY),
        legend=dict(orientation="h", y=1.12, x=1.0, xanchor="right", bgcolor="rgba(0,0,0,0)"),
        height=400,
        margin=dict(l=52, r=16, t=48, b=32),
        hoverlabel=CHART_HOVER,
    )
    fig.update_xaxes(gridcolor=CHART_GRID_COLOR, zerolinecolor=CHART_GRID_COLOR, tickfont=dict(color=CHART_MUTED_COLOR))
    fig.update_yaxes(gridcolor=CHART_GRID_COLOR, zerolinecolor="rgba(148, 163, 184, 0.25)", tickfont=dict(color=CHART_MUTED_COLOR))
    return fig


def create_soc_chart(rows: List[Dict[str, Any]]) -> go.Figure:
    if not rows:
        return _empty_figure("Battery SOC", "No data available for this range", height=260)

    ts = [_parse_stored_ts(r["timestamp"]).astimezone() for r in rows]
    soc = [r.get("soc") or 0 for r in rows]
    mode = "lines+markers" if len(rows) <= 120 else "lines"
    trace_cls = go.Scattergl if len(rows) > 3000 else go.Scatter

    fig = go.Figure()
    fig.add_trace(trace_cls(
        x=ts, y=soc, name="SOC",
        line=dict(color="#06b6d4", width=2.5),
        fill="tozeroy",
        fillcolor="rgba(6, 182, 212, 0.12)",
        mode=mode,
        marker=dict(size=4, color="#22d3ee"),
        hovertemplate="SOC: <b>%{y:.1f}%</b><extra></extra>",
    ))
    fig.add_hline(y=50, line_dash="dot", line_color="rgba(148, 163, 184, 0.35)", annotation_text="50%", annotation_position="top left", annotation_font_color=CHART_MUTED_COLOR)
    fig.add_hline(y=20, line_dash="dot", line_color="rgba(239, 68, 68, 0.55)", annotation_text="Low 20%", annotation_position="top left", annotation_font_color="#f87171")
    fig.update_layout(
        title=dict(text="Battery SOC", x=0.0, xanchor="left", font=dict(size=15, color="#f1f5f9", family=CHART_FONT_FAMILY)),
        yaxis=dict(range=[0, 105], title="%"),
        hovermode="x unified",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=CHART_TEXT_COLOR, family=CHART_FONT_FAMILY),
        height=300,
        margin=dict(l=44, r=16, t=42, b=28),
        hoverlabel=CHART_HOVER,
    )
    fig.update_xaxes(gridcolor=CHART_GRID_COLOR, tickfont=dict(color=CHART_MUTED_COLOR))
    fig.update_yaxes(gridcolor=CHART_GRID_COLOR, tickfont=dict(color=CHART_MUTED_COLOR))
    return fig


def create_cost_chart(rows: List[Dict[str, Any]], buy_pln: float, sell_pln: float) -> Optional[go.Figure]:
    """Pure builder for cumulative estimated net grid cost (grosze), gap-capped."""
    if not rows:
        return None

    cum = 0.0
    cts, cvals = [], []
    prev_t = None
    prev_gp = 0.0
    for r in rows:
        t = _parse_stored_ts(r["timestamp"]).astimezone()
        gp = float(r.get("grid_power") or 0.0)
        if prev_t is not None:
            dt_s = (t - prev_t).total_seconds()
            if 0.0 < dt_s <= MAX_INTEGRATION_GAP_SEC:
                dt_h = dt_s / 3600.0
                avg_gp = (prev_gp + gp) / 2.0
                if avg_gp > 0.001:
                    cum += avg_gp * dt_h * buy_pln
                elif avg_gp < -0.001:
                    cum -= (-avg_gp) * dt_h * sell_pln
        cts.append(t)
        cvals.append(round(cum, 4))
        prev_t = t
        prev_gp = gp

    if not cvals:
        return None

    grosze_vals = [int(round(v * 100)) for v in cvals]
    hover_text = [f"Net {v:.2f} PLN ({g:+d} gr)" for v, g in zip(cvals, grosze_vals)]
    fig = go.Figure(go.Scatter(
        x=cts,
        y=grosze_vals,
        name="Net cumulative (grosze)",
        line=dict(color="#f43f5e", width=2.4),
        fill="tozeroy",
        fillcolor="rgba(244, 63, 94, 0.10)",
        hovertemplate="%{text}<extra></extra>",
        text=hover_text,
    ))
    gmin = min(grosze_vals)
    gmax = max(grosze_vals)
    y_range = [min(gmin - 5, 0), max(gmax + 5, 1)]
    fig.update_layout(
        title=dict(
            text=f"Est. Cumulative Net Grid Cost (buy {int(round(buy_pln * 100))} / sell {int(round(sell_pln * 100))} gr/kWh)",
            x=0.0, xanchor="left",
            font=dict(size=14, color="#f1f5f9", family=CHART_FONT_FAMILY),
        ),
        height=220,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=CHART_TEXT_COLOR, size=11, family=CHART_FONT_FAMILY),
        margin=dict(t=40, b=24, l=48, r=16),
        yaxis=dict(title="grosze (net)", gridcolor=CHART_GRID_COLOR, zerolinecolor="rgba(148,163,184,0.28)", range=y_range, tickfont=dict(color=CHART_MUTED_COLOR)),
        xaxis=dict(gridcolor=CHART_GRID_COLOR, tickfont=dict(color=CHART_MUTED_COLOR)),
        hovermode="x unified",
        hoverlabel=CHART_HOVER,
    )
    return fig


def create_maintenance_chart(runs: List[Dict[str, Any]]) -> go.Figure:
    runs_sorted = sorted(runs, key=lambda x: x.get("run_timestamp", ""))
    times = []
    rows_p = []
    buckets_c = []
    for r in runs_sorted:
        ts = r.get("run_timestamp")
        times.append(_parse_stored_ts(ts).astimezone() if ts else None)
        rows_p.append(r.get("rows_processed") or 0)
        buckets_c.append(r.get("buckets_created") or 0)

    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=times, y=rows_p, name="Rows Processed",
        mode="lines+markers", line=dict(color="#38bdf8", width=2),
    ))
    fig.add_trace(go.Scatter(
        x=times, y=buckets_c, name="Agg rows updated",
        mode="lines+markers", line=dict(color="#10b981", width=2),
    ))
    fig.update_layout(
        xaxis_title="",
        yaxis_title="Count",
        height=270,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=CHART_TEXT_COLOR, size=11, family=CHART_FONT_FAMILY),
        margin=dict(t=16, b=32, l=50, r=12),
        legend=dict(orientation="h", y=-0.18, x=0.5, xanchor="center", bgcolor="rgba(0,0,0,0)"),
        xaxis=dict(gridcolor=CHART_GRID_COLOR, tickfont=dict(color=CHART_MUTED_COLOR)),
        yaxis=dict(gridcolor=CHART_GRID_COLOR, tickfont=dict(color=CHART_MUTED_COLOR)),
        hovermode="x unified",
        hoverlabel=CHART_HOVER,
    )
    return fig
