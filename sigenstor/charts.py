"""Pure Plotly figure builders and display formatting helpers."""
import math
from typing import Any, Dict, List, Optional, Tuple

import plotly.graph_objects as go
from plotly.subplots import make_subplots

from .analytics import MAX_INTEGRATION_GAP_SEC, _parse_stored_ts, compute_battery_eta, to_local
from .config import GRID_STATUS_MAP, get_battery_capacity_kwh, load_config
from .tariffs import (
    BILLING_MODES,
    TAURON_TARIFFS,
    get_active_billing_mode,
    get_active_tariff_id,
    get_net_metering_ratio,
    get_sell_price_at,
    get_tariff_zone_at,
)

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


def _build_tou_peak_shapes(ts_list: List[Any], tariff_id: str, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Build subtle vertical background bands for Tauron peak/mid-peak hours on <=48h windows."""
    if len(ts_list) < 2 or tariff_id not in ("tauron_g12", "tauron_g12w", "tauron_g13"):
        return []
    span_h = (ts_list[-1] - ts_list[0]).total_seconds() / 3600.0
    if span_h <= 0 or span_h > 50:
        return []

    shapes: List[Dict[str, Any]] = []
    cur_t = ts_list[0].replace(minute=0, second=0, microsecond=0)
    end_t = ts_list[-1]
    from datetime import timedelta

    band_start = None
    band_key = None

    def _flush(t_end):
        if band_start is None or band_key not in ("peak", "mid_peak"):
            return
        fill = "rgba(244, 63, 94, 0.08)" if band_key == "peak" else "rgba(245, 158, 11, 0.05)"
        shapes.append(dict(
            type="rect",
            xref="x",
            yref="paper",
            x0=max(band_start, ts_list[0]),
            x1=min(t_end, end_t),
            y0=0,
            y1=1,
            fillcolor=fill,
            line=dict(width=0),
            layer="below",
        ))

    while cur_t <= end_t:
        z = get_tariff_zone_at(cur_t, tariff_id, cfg)
        if z.key != band_key:
            _flush(cur_t)
            band_start = cur_t
            band_key = z.key
        cur_t += timedelta(hours=1)
    _flush(end_t)
    return shapes


def create_power_chart(
    rows: List[Dict[str, Any]], title: str = "Power over time", visible: Optional[Dict[str, bool]] = None
) -> go.Figure:
    if not rows:
        return _empty_figure(title, "No data available for this range", height=360)

    cfg = load_config()
    if visible is None:
        visible = cfg.get("power_visible", {"PV": True, "Battery": True, "Grid": True, "Load": True}).copy()

    ts = [to_local(_parse_stored_ts(r["timestamp"])) for r in rows]
    pv = [r.get("pv_power") or 0 for r in rows]
    bat = [r.get("battery_power") or 0 for r in rows]
    grid = [r.get("grid_power") or 0 for r in rows]
    load = [r.get("load_power") or 0 for r in rows]

    use_gl = len(rows) > 4000
    trace_cls = go.Scattergl if use_gl else go.Scatter
    fig = go.Figure()

    def vis(name: str):
        return True if visible.get(name, True) else "legendonly"

    pv_kwargs: Dict[str, Any] = dict(
        x=ts, y=pv, name="PV",
        line=dict(color="#fbbf24", width=2.4),
        visible=vis("PV"),
        hovertemplate="PV: <b>%{y:.3f} kW</b><extra></extra>",
    )
    if not use_gl:
        pv_kwargs["fill"] = "tozeroy"
        pv_kwargs["fillcolor"] = "rgba(251, 191, 36, 0.14)"

    load_kwargs: Dict[str, Any] = dict(
        x=ts, y=load, name="Load",
        line=dict(color="#fb923c", width=2.2),
        visible=vis("Load"),
        hovertemplate="Load: <b>%{y:.3f} kW</b><extra></extra>",
    )
    if not use_gl:
        load_kwargs["fill"] = "tozeroy"
        load_kwargs["fillcolor"] = "rgba(251, 146, 60, 0.06)"

    fig.add_trace(trace_cls(**pv_kwargs))
    fig.add_trace(trace_cls(
        x=ts, y=bat, name="Battery",
        line=dict(color="#34d399", width=2.3),
        visible=vis("Battery"),
        hovertemplate="Battery: <b>%{y:.3f} kW</b><extra></extra>",
    ))
    fig.add_trace(trace_cls(
        x=ts, y=grid, name="Grid",
        line=dict(color="#38bdf8", width=2.1),
        visible=vis("Grid"),
        hovertemplate="Grid: <b>%{y:.3f} kW</b><extra></extra>",
    ))
    fig.add_trace(trace_cls(**load_kwargs))

    tid = get_active_tariff_id(cfg)
    shapes = _build_tou_peak_shapes(ts, tid, cfg)

    fig.update_layout(
        title=dict(text=title, x=0.0, xanchor="left", font=dict(size=15, color="#f1f5f9", family=CHART_FONT_FAMILY)),
        xaxis_title="",
        yaxis_title="Power (kW)",
        hovermode="x unified",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(15, 23, 42, 0.32)",
        font=dict(color=CHART_TEXT_COLOR, family=CHART_FONT_FAMILY),
        legend=dict(
            orientation="h", y=1.13, x=1.0, xanchor="right",
            bgcolor="rgba(0,0,0,0)", font=dict(size=11.5, color="#cbd5e1"),
        ),
        height=410,
        margin=dict(l=54, r=18, t=52, b=34),
        hoverlabel=CHART_HOVER,
        shapes=shapes,
    )
    fig.update_xaxes(
        gridcolor=CHART_GRID_COLOR,
        zeroline=False,
        tickfont=dict(color=CHART_MUTED_COLOR, size=11),
        showspikes=True,
        spikemode="across",
        spikesnap="cursor",
        spikecolor="rgba(148, 163, 184, 0.35)",
        spikethickness=1,
        spikedash="dot",
    )
    fig.update_yaxes(
        gridcolor=CHART_GRID_COLOR,
        zeroline=True,
        zerolinecolor="rgba(148, 163, 184, 0.32)",
        zerolinewidth=1.2,
        tickfont=dict(color=CHART_MUTED_COLOR, size=11),
    )
    return fig


def create_soc_chart(rows: List[Dict[str, Any]]) -> go.Figure:
    if not rows:
        return _empty_figure("Battery SOC", "No data available for this range", height=260)

    ts = [to_local(_parse_stored_ts(r["timestamp"])) for r in rows]
    soc = [r.get("soc") or 0 for r in rows]
    mode = "lines+markers" if len(rows) <= 90 else "lines"
    use_gl = len(rows) > 4000
    trace_cls = go.Scattergl if use_gl else go.Scatter

    soc_kwargs: Dict[str, Any] = dict(
        x=ts, y=soc, name="SOC",
        line=dict(color="#22d3ee", width=2.6),
        mode=mode,
        marker=dict(size=4, color="#67e8f9"),
        hovertemplate="SOC: <b>%{y:.1f}%</b><extra></extra>",
    )
    if not use_gl:
        soc_kwargs["fill"] = "tozeroy"
        soc_kwargs["fillcolor"] = "rgba(6, 182, 212, 0.16)"

    fig = go.Figure()
    fig.add_trace(trace_cls(**soc_kwargs))
    fig.add_hrect(y0=0, y1=20, fillcolor="rgba(239, 68, 68, 0.07)", line_width=0, layer="below")
    fig.add_hline(y=50, line_dash="dot", line_color="rgba(148, 163, 184, 0.32)", annotation_text="50%", annotation_position="top left", annotation_font_color=CHART_MUTED_COLOR)
    fig.add_hline(y=20, line_dash="dot", line_color="rgba(248, 113, 113, 0.55)", annotation_text="Reserve 20%", annotation_position="top left", annotation_font_color="#f87171")
    fig.update_layout(
        title=dict(text="Battery State of Charge", x=0.0, xanchor="left", font=dict(size=15, color="#f1f5f9", family=CHART_FONT_FAMILY)),
        yaxis=dict(range=[0, 105], title="%"),
        hovermode="x unified",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(15, 23, 42, 0.32)",
        font=dict(color=CHART_TEXT_COLOR, family=CHART_FONT_FAMILY),
        height=300,
        margin=dict(l=46, r=18, t=46, b=30),
        hoverlabel=CHART_HOVER,
    )
    fig.update_xaxes(
        gridcolor=CHART_GRID_COLOR,
        tickfont=dict(color=CHART_MUTED_COLOR, size=11),
        showspikes=True,
        spikemode="across",
        spikecolor="rgba(148, 163, 184, 0.35)",
        spikethickness=1,
        spikedash="dot",
    )
    fig.update_yaxes(gridcolor=CHART_GRID_COLOR, tickfont=dict(color=CHART_MUTED_COLOR, size=11))
    return fig


def create_cost_chart(
    rows: List[Dict[str, Any]],
    buy_pln: float,
    sell_pln: float,
    tariff_id: Optional[str] = None,
    billing_mode: Optional[str] = None,
) -> Optional[go.Figure]:
    """Pure builder for cumulative estimated net grid cost (PLN), gap-capped, ToU & Net-Metering aware."""
    if not rows:
        return None

    cfg = load_config()
    tid = tariff_id if tariff_id is not None else get_active_tariff_id(cfg)
    bm = billing_mode if billing_mode is not None else get_active_billing_mode(cfg)
    nm_ratio = get_net_metering_ratio(bm, cfg)
    use_tou = tid in TAURON_TARIFFS and tid != "custom"

    cum_pln = 0.0
    credit_bank_kwh = 0.0
    cts, cvals = [], []
    prev_t = None
    prev_gp = 0.0
    hour_cache: Dict[Tuple[int, int, int, int], Tuple[float, float]] = {}

    for r in rows:
        t = to_local(_parse_stored_ts(r["timestamp"]))
        gp = float(r.get("grid_power") or 0.0)
        if prev_t is not None:
            dt_s = (t - prev_t).total_seconds()
            if 0.0 < dt_s <= MAX_INTEGRATION_GAP_SEC:
                dt_h = dt_s / 3600.0
                if use_tou:
                    hk = (t.year, t.month, t.day, t.hour)
                    rates = hour_cache.get(hk)
                    if rates is None:
                        rates = (get_tariff_zone_at(t, tid, cfg).price_pln, get_sell_price_at(t, cfg, bm))
                        hour_cache[hk] = rates
                    eff_buy, eff_sell = rates
                else:
                    eff_buy, eff_sell = buy_pln, sell_pln

                avg_gp = (prev_gp + gp) / 2.0
                if nm_ratio is not None:
                    # Net-metering running energy bank: exports build kWh credit, imports consume it first
                    if avg_gp < -0.001:
                        credit_bank_kwh += (-avg_gp) * dt_h * nm_ratio
                    elif avg_gp > 0.001:
                        imp_kwh = avg_gp * dt_h
                        used_credit = min(credit_bank_kwh, imp_kwh)
                        credit_bank_kwh -= used_credit
                        billed_kwh = imp_kwh - used_credit
                        cum_pln += billed_kwh * eff_buy
                else:
                    if avg_gp > 0.001:
                        cum_pln += avg_gp * dt_h * eff_buy
                    elif avg_gp < -0.001:
                        cum_pln -= (-avg_gp) * dt_h * eff_sell

        cts.append(t)
        cvals.append(round(cum_pln, 3))
        prev_t = t
        prev_gp = gp

    if not cvals:
        return None

    final_val = cvals[-1]
    line_col = "#10b981" if final_val <= 0 else "#f43f5e"
    fill_col = "rgba(16, 185, 129, 0.12)" if final_val <= 0 else "rgba(244, 63, 94, 0.12)"
    hover_text = [f"Net: <b>{v:+.2f} PLN</b>" for v in cvals]

    fig = go.Figure(go.Scatter(
        x=cts,
        y=cvals,
        name="Net cumulative (PLN)",
        line=dict(color=line_col, width=2.5),
        fill="tozeroy",
        fillcolor=fill_col,
        hovertemplate="%{text}<extra></extra>",
        text=hover_text,
    ))

    vmin = min(cvals)
    vmax = max(cvals)
    pad = max(0.15, (vmax - vmin) * 0.15)
    y_range = [min(vmin - pad, 0.0), max(vmax + pad, 0.2)]

    t_short = TAURON_TARIFFS[tid]["short"] if tid in TAURON_TARIFFS else "Custom"
    bm_short = BILLING_MODES.get(bm, {}).get("short", bm)
    title_str = f"Est. Cumulative Grid Bill (PLN) — {t_short} · {bm_short}"
    fig.add_hline(y=0, line_dash="dot", line_color="rgba(148, 163, 184, 0.35)")

    fig.update_layout(
        title=dict(
            text=title_str,
            x=0.0, xanchor="left",
            font=dict(size=14, color="#f1f5f9", family=CHART_FONT_FAMILY),
        ),
        height=240,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(15, 23, 42, 0.32)",
        font=dict(color=CHART_TEXT_COLOR, size=11, family=CHART_FONT_FAMILY),
        margin=dict(t=44, b=28, l=54, r=18),
        yaxis=dict(
            title="PLN",
            gridcolor=CHART_GRID_COLOR,
            zeroline=False,
            range=y_range,
            tickfont=dict(color=CHART_MUTED_COLOR, size=11),
        ),
        xaxis=dict(
            gridcolor=CHART_GRID_COLOR,
            tickfont=dict(color=CHART_MUTED_COLOR, size=11),
            showspikes=True,
            spikemode="across",
            spikecolor="rgba(148, 163, 184, 0.35)",
            spikethickness=1,
            spikedash="dot",
        ),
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


def create_daily_history_chart(daily_rows: List[Dict[str, Any]], title: Optional[str] = None) -> go.Figure:
    """Daily energy bar chart (PV, Grid Import, Grid Export) + Load + Self-Sufficiency % line."""
    if not daily_rows:
        return _empty_figure(title or "Daily Energy History", "No daily history available for this period", height=300)

    dates = [r["date"] for r in daily_rows]
    pv = [r["pv"] for r in daily_rows]
    g_in = [r["grid_import"] for r in daily_rows]
    g_out = [r["grid_export"] for r in daily_rows]
    load = [r["load"] for r in daily_rows]
    self_pct = [r["self_sufficiency_pct"] for r in daily_rows]

    fig = make_subplots(specs=[[{"secondary_y": True}]])
    fig.add_trace(
        go.Bar(
            x=dates, y=pv, name="PV",
            marker=dict(color="#f59e0b", cornerradius=3),
            hovertemplate="PV: <b>%{y:.2f} kWh</b><extra></extra>",
        ),
        secondary_y=False,
    )
    fig.add_trace(
        go.Bar(
            x=dates, y=g_in, name="Grid import",
            marker=dict(color="#3b82f6", cornerradius=3),
            hovertemplate="Grid in: <b>%{y:.2f} kWh</b><extra></extra>",
        ),
        secondary_y=False,
    )
    fig.add_trace(
        go.Bar(
            x=dates, y=g_out, name="Grid export",
            marker=dict(color="#f43f5e", cornerradius=3),
            hovertemplate="Grid out: <b>%{y:.2f} kWh</b><extra></extra>",
        ),
        secondary_y=False,
    )
    fig.add_trace(
        go.Scatter(
            x=dates, y=load, name="House load",
            mode="lines",
            line=dict(color="#fb923c", width=2, dash="dot"),
            hovertemplate="Load: <b>%{y:.2f} kWh</b><extra></extra>",
        ),
        secondary_y=False,
    )
    fig.add_trace(
        go.Scatter(
            x=dates, y=self_pct, name="Self-sufficiency %",
            mode="lines+markers",
            line=dict(color="#10b981", width=2.4),
            marker=dict(size=5, color="#34d399"),
            hovertemplate="Self-sufficiency: <b>%{y:.1f}%</b><extra></extra>",
        ),
        secondary_y=True,
    )

    fig.update_layout(
        barmode="group",
        hovermode="x unified",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=CHART_TEXT_COLOR, size=11, family=CHART_FONT_FAMILY),
        height=310,
        margin=dict(t=24, b=36, l=48, r=48),
        legend=dict(orientation="h", y=1.14, x=0.5, xanchor="center", bgcolor="rgba(0,0,0,0)"),
        hoverlabel=CHART_HOVER,
    )
    fig.update_xaxes(type="category", gridcolor="rgba(0,0,0,0)", tickfont=dict(color=CHART_MUTED_COLOR), automargin=True)
    fig.update_yaxes(
        title_text="Energy (kWh)",
        gridcolor=CHART_GRID_COLOR,
        rangemode="tozero",
        tickfont=dict(color=CHART_MUTED_COLOR),
        secondary_y=False,
    )
    fig.update_yaxes(
        title_text="Self-sufficiency (%)",
        range=[0, 108],
        showgrid=False,
        tickfont=dict(color="#34d399"),
        title_font=dict(color="#34d399"),
        secondary_y=True,
    )
    return fig


def create_monthly_overview_chart(
    monthly_rows: List[Dict[str, Any]],
    nm_ratio: Optional[float] = 0.80,
    initial_bank_kwh: float = 0.0,
) -> go.Figure:
    """12-month energy overview chart (PV, Grid Import, Grid Export, Load) plus
    running Net-Metering Opusty credit bank (kWh) when `nm_ratio` is set, or Self-Sufficiency % for Net-Billing.
    """
    if not monthly_rows:
        return _empty_figure("Monthly Energy Overview", "No monthly history available yet", height=320)

    months = [r["month"] for r in monthly_rows]
    pv = [float(r.get("pv", 0.0)) for r in monthly_rows]
    g_in = [float(r.get("grid_import", 0.0)) for r in monthly_rows]
    g_out = [float(r.get("grid_export", 0.0)) for r in monthly_rows]
    load = [float(r.get("load", 0.0)) for r in monthly_rows]
    self_pct = [float(r.get("self_sufficiency_pct", 0.0)) for r in monthly_rows]

    fig = make_subplots(specs=[[{"secondary_y": True}]])
    fig.add_trace(
        go.Bar(
            x=months, y=pv, name="PV",
            marker=dict(color="#f59e0b", cornerradius=4),
            hovertemplate="PV: <b>%{y:.1f} kWh</b><extra></extra>",
        ),
        secondary_y=False,
    )
    fig.add_trace(
        go.Bar(
            x=months, y=g_in, name="Grid import",
            marker=dict(color="#3b82f6", cornerradius=4),
            hovertemplate="Grid in: <b>%{y:.1f} kWh</b><extra></extra>",
        ),
        secondary_y=False,
    )
    fig.add_trace(
        go.Bar(
            x=months, y=g_out, name="Grid export",
            marker=dict(color="#f43f5e", cornerradius=4),
            hovertemplate="Grid out: <b>%{y:.1f} kWh</b><extra></extra>",
        ),
        secondary_y=False,
    )
    fig.add_trace(
        go.Scatter(
            x=months, y=load, name="House load",
            mode="lines+markers",
            line=dict(color="#fb923c", width=2.2, dash="dot"),
            marker=dict(size=5, color="#fb923c"),
            hovertemplate="Load: <b>%{y:.1f} kWh</b><extra></extra>",
        ),
        secondary_y=False,
    )

    if nm_ratio is not None:
        bank = max(0.0, float(initial_bank_kwh or 0.0))
        bank_series: List[float] = []
        for imp, exp in zip(g_in, g_out):
            bank = max(0.0, bank + exp * nm_ratio - imp)
            bank_series.append(round(bank, 1))
        fig.add_trace(
            go.Scatter(
                x=months, y=bank_series,
                name=f"Opusty Credit Bank ({int(nm_ratio * 100)}%)",
                mode="lines+markers",
                line=dict(color="#22d3ee", width=2.8),
                marker=dict(size=7, color="#67e8f9", line=dict(color="#0f172a", width=1.2)),
                hovertemplate="Opusty bank: <b>%{y:.1f} kWh</b><extra></extra>",
            ),
            secondary_y=True,
        )
        sec_title = "Opusty Credit Bank (kWh)"
        sec_color = "#22d3ee"
        sec_range = None
    else:
        fig.add_trace(
            go.Scatter(
                x=months, y=self_pct, name="Self-sufficiency %",
                mode="lines+markers",
                line=dict(color="#10b981", width=2.6),
                marker=dict(size=6, color="#34d399"),
                hovertemplate="Self-sufficiency: <b>%{y:.1f}%</b><extra></extra>",
            ),
            secondary_y=True,
        )
        sec_title = "Self-sufficiency (%)"
        sec_color = "#34d399"
        sec_range = [0, 108]

    fig.update_layout(
        barmode="group",
        hovermode="x unified",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=CHART_TEXT_COLOR, size=11, family=CHART_FONT_FAMILY),
        height=320,
        margin=dict(t=28, b=36, l=52, r=56),
        legend=dict(orientation="h", y=1.14, x=0.5, xanchor="center", bgcolor="rgba(0,0,0,0)"),
        hoverlabel=CHART_HOVER,
    )
    fig.update_xaxes(type="category", gridcolor="rgba(0,0,0,0)", tickfont=dict(color=CHART_MUTED_COLOR), automargin=True)
    fig.update_yaxes(
        title_text="Energy (kWh)",
        gridcolor=CHART_GRID_COLOR,
        rangemode="tozero",
        tickfont=dict(color=CHART_MUTED_COLOR),
        secondary_y=False,
    )
    sec_y_kwargs: Dict[str, Any] = dict(
        title_text=sec_title,
        showgrid=False,
        rangemode="tozero",
        tickfont=dict(color=sec_color),
        title_font=dict(color=sec_color),
        secondary_y=True,
    )
    if sec_range is not None:
        sec_y_kwargs["range"] = sec_range
    fig.update_yaxes(**sec_y_kwargs)
    return fig


def render_energy_flow_svg(
    soc: Optional[float],
    pv: Optional[float],
    battery: Optional[float],
    grid: Optional[float],
    load: Optional[float],
    grid_status: Optional[int],
    capacity_kwh: float = 18.0,
    reserve_soc: float = 10.0,
    target_charge_soc: float = 100.0,
    show_eta_text: bool = True,
) -> str:
    """Render an animated SVG real-time energy flow hero diagram.
    Shows Solar PV (top), Grid (left), Battery with SOC progress ring & ETA (right),
    Home Load (bottom), and central SigenStor inverter hub with directional animated power flows.
    """
    pv_v = max(0.0, float(pv or 0.0))
    bat_v = float(battery or 0.0)
    grid_v = float(grid or 0.0)
    load_v = max(0.0, float(load or 0.0))
    soc_v = max(0.0, min(100.0, float(soc or 0.0)))
    eta = compute_battery_eta(soc_v, bat_v, capacity_kwh, reserve_soc=reserve_soc, target_charge_soc=target_charge_soc)

    def _flow_speed(kw: float) -> float:
        return max(0.55, min(2.6, 2.2 / max(abs(kw), 0.35)))

    # PV -> Hub (top to center)
    pv_active = pv_v > 0.02
    pv_color = "#f59e0b" if pv_active else "#334155"
    pv_dur = _flow_speed(pv_v)

    # Hub -> Home (center to bottom)
    load_active = load_v > 0.02
    load_color = "#f97316" if load_active else "#334155"
    load_dur = _flow_speed(load_v)

    # Grid <-> Hub (left <-> center)
    grid_importing = grid_v > 0.02
    grid_exporting = grid_v < -0.02
    grid_active = grid_importing or grid_exporting
    grid_color = "#3b82f6" if grid_importing else ("#a78bfa" if grid_exporting else "#334155")
    grid_sub = "Importing" if grid_importing else ("Exporting" if grid_exporting else "Balanced")
    grid_dur = _flow_speed(grid_v)
    grid_dir_cls = "sigen-flow-fwd" if grid_importing else "sigen-flow-rev"

    # Hub <-> Battery (center <-> right)
    bat_charging = bat_v > 0.02
    bat_discharging = bat_v < -0.02
    bat_active = bat_charging or bat_discharging
    bat_color = "#06b6d4" if bat_charging else ("#10b981" if bat_discharging else "#64748b")
    bat_sub = "Charging" if bat_charging else ("Discharging" if bat_discharging else "Standby")
    bat_dur = _flow_speed(bat_v)
    bat_dir_cls = "sigen-flow-fwd" if bat_charging else "sigen-flow-rev"

    # Circular SOC progress ring around Battery node (r=44)
    ring_r = 44
    ring_circ = 2.0 * math.pi * ring_r
    ring_dash = ring_circ * (soc_v / 100.0)
    soc_ring_color = "#ef4444" if soc_v < 20 else ("#f59e0b" if soc_v < 50 else "#10b981")

    hub_glow = "#10b981" if grid_status == 0 else "#f59e0b"
    hub_status = "ON GRID" if grid_status == 0 else ("OFF GRID" if grid_status is not None else "ONLINE")

    def _animated_line(path_d: str, active: bool, color: str, dur: float, cls: str = "sigen-flow-fwd") -> str:
        base = f'<path d="{path_d}" fill="none" stroke="rgba(148,163,184,0.16)" stroke-width="4" stroke-linecap="round"/>'
        if not active:
            return base
        glow = f'<path d="{path_d}" fill="none" stroke="{color}" stroke-opacity="0.22" stroke-width="8" stroke-linecap="round"/>'
        dash = (
            f'<path d="{path_d}" fill="none" stroke="{color}" stroke-width="3.5" '
            f'stroke-linecap="round" stroke-dasharray="10 14" class="{cls}" '
            f'style="animation-duration:{dur:.2f}s;"/>'
        )
        return base + glow + dash

    # Paths:
    # PV (280, 90) -> Hub (280, 146)
    p_pv = _animated_line("M 280 96 L 280 142", pv_active, pv_color, pv_dur, "sigen-flow-fwd")
    # Hub (280, 198) -> Home (280, 240)
    p_load = _animated_line("M 280 198 L 280 242", load_active, load_color, load_dur, "sigen-flow-fwd")
    # Grid (138, 170) <-> Hub (232, 170)
    p_grid = _animated_line("M 142 170 L 230 170", grid_active, grid_color, grid_dur, grid_dir_cls)
    # Hub (328, 170) <-> Battery (414, 170)
    p_bat = _animated_line("M 330 170 L 414 170", bat_active, bat_color, bat_dur, bat_dir_cls)

    pv_kw_str = "0.00 kW" if pv_v < 0.005 else f"{pv_v:.2f} kW"
    load_kw_str = "0.00 kW" if load_v < 0.005 else f"{load_v:.2f} kW"
    grid_kw_str = "0.00 kW" if abs(grid_v) < 0.005 else f"{abs(grid_v):.2f} kW"
    bat_kw_str = "0.00 kW" if abs(bat_v) < 0.005 else f"{abs(bat_v):.2f} kW"
    bat_flow_pill = (
        f"{bat_kw_str} →" if bat_charging else (f"← {bat_kw_str}" if bat_discharging else "0.00 kW")
    )
    bat_pill_text_color = "#22d3ee" if bat_charging else ("#34d399" if bat_discharging else "#94a3b8")

    eta_svg_markup = (
        f"""
          <!-- ETA caption below battery node -->
          <text y="64" text-anchor="middle" fill="#e2e8f0" font-size="10.5" font-weight="600">{eta['label']}</text>
          <text y="78" text-anchor="middle" fill="#64748b" font-size="9.5">{eta['clock']}</text>
        """
        if show_eta_text
        else ""
    )

    return f"""
    <div style="width:100%; display:flex; justify-content:center; align-items:center;">
      <svg viewBox="0 0 560 338" style="width:100%; max-width:640px; height:auto; display:block;" xmlns="http://www.w3.org/2000/svg">
        <defs>
          <radialGradient id="sigenHubGrad" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stop-color="{hub_glow}" stop-opacity="0.22"/>
            <stop offset="100%" stop-color="#0f172a" stop-opacity="0"/>
          </radialGradient>
        </defs>

        <!-- Ambient center glow -->
        <circle cx="280" cy="170" r="76" fill="url(#sigenHubGrad)"/>

        <!-- Animated flow lines -->
        {p_pv}
        {p_load}
        {p_grid}
        {p_bat}

        <!-- Battery power badge above the SIGENSTOR <-> BATTERY connecting line -->
        <g transform="translate(372, 146)">
          <rect x="-36" y="-11" width="72" height="20" rx="10"
                fill="#0b1222" stroke="{bat_color}" stroke-opacity="0.55" stroke-width="1"/>
          <text y="3" text-anchor="middle" fill="{bat_pill_text_color}" font-size="10.5" font-weight="700">{bat_flow_pill}</text>
        </g>

        <!-- Central Inverter Hub -->
        <rect x="232" y="144" width="96" height="52" rx="14"
              fill="#0f172a" stroke="{hub_glow}" stroke-opacity="0.55" stroke-width="1.5"/>
        <text x="280" y="166" text-anchor="middle" fill="#f8fafc" font-size="11" font-weight="700" letter-spacing="0.06em">SIGENSTOR</text>
        <text x="280" y="183" text-anchor="middle" fill="{hub_glow}" font-size="9.5" font-weight="600" letter-spacing="0.08em">{hub_status}</text>

        <!-- TOP NODE: SOLAR PV -->
        <g transform="translate(280, 50)">
          <circle r="44" fill="#111a2e" stroke="{pv_color}" stroke-width="2" stroke-opacity="0.85"/>
          <text y="-16" text-anchor="middle" fill="#fbbf24" font-size="10" font-weight="700" letter-spacing="0.06em">SOLAR PV</text>
          <text y="6" text-anchor="middle" fill="#f8fafc" font-size="15.5" font-weight="700">{pv_kw_str}</text>
          <text y="23" text-anchor="middle" fill="#94a3b8" font-size="9.5">{'Generating' if pv_active else 'Standby'}</text>
        </g>

        <!-- LEFT NODE: GRID -->
        <g transform="translate(94, 170)">
          <circle r="46" fill="#111a2e" stroke="{grid_color}" stroke-width="2" stroke-opacity="0.85"/>
          <text y="-17" text-anchor="middle" fill="{'#60a5fa' if grid_importing else ('#c4b5fd' if grid_exporting else '#94a3b8')}" font-size="10" font-weight="700" letter-spacing="0.06em">GRID</text>
          <text y="5" text-anchor="middle" fill="#f8fafc" font-size="15.5" font-weight="700">{grid_kw_str}</text>
          <text y="23" text-anchor="middle" fill="#94a3b8" font-size="9.5">{grid_sub}</text>
        </g>

        <!-- RIGHT NODE: BATTERY (clean 3-line layout + SOC ring + ETA below) -->
        <g transform="translate(464, 170)">
          <circle r="46" fill="#111a2e" stroke="rgba(148,163,184,0.18)" stroke-width="2"/>
          <circle r="{ring_r}" fill="none" stroke="rgba(148,163,184,0.14)" stroke-width="4.5"/>
          <circle r="{ring_r}" fill="none" stroke="{soc_ring_color}" stroke-width="4.5"
                  stroke-linecap="round"
                  stroke-dasharray="{ring_dash:.2f} {ring_circ:.2f}"
                  transform="rotate(-90)"/>
          <text y="-17" text-anchor="middle" fill="{'#22d3ee' if bat_charging else ('#34d399' if bat_discharging else '#94a3b8')}" font-size="10" font-weight="700" letter-spacing="0.06em">BATTERY</text>
          <text y="6" text-anchor="middle" fill="#f8fafc" font-size="17" font-weight="800">{soc_v:.1f}%</text>
          <text y="23" text-anchor="middle" fill="#94a3b8" font-size="9.5">{bat_sub}</text>{eta_svg_markup}
        </g>

        <!-- BOTTOM NODE: HOME LOAD -->
        <g transform="translate(280, 286)">
          <circle r="44" fill="#111a2e" stroke="{load_color}" stroke-width="2" stroke-opacity="0.85"/>
          <text y="-15" text-anchor="middle" fill="#fb923c" font-size="10" font-weight="700" letter-spacing="0.06em">HOME LOAD</text>
          <text y="7" text-anchor="middle" fill="#f8fafc" font-size="15.5" font-weight="700">{load_kw_str}</text>
          <text y="23" text-anchor="middle" fill="#94a3b8" font-size="9.5">Active draw</text>
        </g>
      </svg>
    </div>
    """
