"""NiceGUI UI layout, views, and live update handlers."""
import asyncio
import csv
import html
import json
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from io import StringIO
from typing import Any, Callable, Deque, Dict, Optional, Tuple

from nicegui import ui

from .analytics import (
    _parse_stored_ts,
    get_local_now,
    get_local_tz,
    smooth_rows,
    smoothing_button_props,
)
from .charts import (
    create_cost_chart,
    create_maintenance_chart,
    create_period_energy_chart,
    create_power_chart,
    create_sankey_figure,
    create_soc_chart,
    create_split_period_energy_charts,
    format_kw,
    make_mix_donut,
    make_soc_gauge,
    status_badge,
)
from .config import (
    APP_TITLE,
    REGISTERS,
    get_battery_capacity_kwh,
    get_current_prices_pln,
    load_config,
    logger,
    save_config,
)
from .db import (
    aggregate_old_data,
    get_aggregation_runs,
    get_composite_readings,
    get_latest_reading,
    get_multi_period_summaries,
    get_recent_raw,
)
from .modbus_client import SigenModbusClient
from .models import Reading
from .poller import poller

SUMMARY_LABEL_MAP = {
    "Today": "Today",
    "Yesterday": "Yesterday",
    "Week (rolling)": "This Week",
    "Month": "This Month",
    "Year": "This Year",
}

REFRESH_INTERVAL_OPTIONS = [2, 5, 10, 15, 25, 30, 60, 120]

GLOBAL_CSS = """
<style>
:root {
  --app-font: "Inter", system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
}
body, .q-page, .q-page-container {
  background-color: #090d16 !important;
  background-image: radial-gradient(ellipse 80% 45% at 50% -10%, rgba(14, 165, 233, 0.09), transparent);
  color: #e2e8f0;
}
body, .q-card, .q-field, .q-item, .nicegui-plotly, .q-btn, .q-tab {
  font-family: var(--app-font) !important;
}
.sigen-header {
  background: rgba(11, 17, 32, 0.88) !important;
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border-bottom: 1px solid rgba(148, 163, 184, 0.14);
}
.sigen-drawer {
  background: #0d1321 !important;
  border-right: 1px solid rgba(148, 163, 184, 0.14) !important;
}
.sigen-card {
  background: linear-gradient(180deg, rgba(22, 31, 48, 0.92) 0%, rgba(15, 23, 42, 0.96) 100%);
  border: 1px solid rgba(148, 163, 184, 0.14);
  border-radius: 14px;
  box-shadow: 0 4px 20px -6px rgba(0, 0, 0, 0.48), inset 0 1px 0 rgba(255, 255, 255, 0.04);
}
.sigen-kpi-card {
  transition: transform 0.18s ease, border-color 0.18s ease, box-shadow 0.18s ease;
}
.sigen-kpi-card:hover {
  transform: translateY(-2px);
  border-color: rgba(56, 189, 248, 0.35);
  box-shadow: 0 10px 26px -8px rgba(0, 0, 0, 0.6), inset 0 1px 0 rgba(255, 255, 255, 0.06);
}
.sigen-nav-btn {
  border-radius: 10px !important;
  padding: 10px 14px !important;
  font-size: 0.92rem !important;
  font-weight: 500 !important;
  transition: background-color 0.16s ease, color 0.16s ease, border-color 0.16s ease !important;
}
.sigen-nav-btn .q-icon {
  font-size: 1.25rem !important;
  margin-right: 10px !important;
}
.sigen-nav-idle, .sigen-nav-idle .q-btn__content, .sigen-nav-idle .q-icon {
  color: #94a3b8 !important;
  border-color: transparent !important;
}
.sigen-nav-idle:hover, .sigen-nav-idle:hover .q-btn__content, .sigen-nav-idle:hover .q-icon {
  color: #f1f5f9 !important;
  background: rgba(148, 163, 184, 0.09) !important;
}
.sigen-nav-active, .sigen-nav-active .q-btn__content, .sigen-nav-active .q-icon {
  color: #38bdf8 !important;
}
.sigen-nav-active {
  background: rgba(14, 165, 233, 0.14) !important;
  border: 1px solid rgba(56, 189, 248, 0.28) !important;
  font-weight: 600 !important;
}
.sigen-table {
  background: transparent !important;
}
.sigen-table thead th {
  color: #94a3b8 !important;
  font-weight: 600 !important;
  border-bottom: 1px solid rgba(148, 163, 184, 0.18) !important;
}
.sigen-table tbody td {
  color: #e2e8f0 !important;
  border-color: rgba(148, 163, 184, 0.08) !important;
}
.value-num {
  font-feature-settings: "tnum" !important;
  letter-spacing: -0.02em;
}
.section-title {
  font-weight: 600;
  letter-spacing: -0.01em;
}
@keyframes sigenPulse {
  0%, 100% { opacity: 1; box-shadow: 0 0 0 0 rgba(52, 211, 153, 0.65); }
  50% { opacity: 0.65; box-shadow: 0 0 0 5px rgba(52, 211, 153, 0); }
}
.sigen-pulse {
  animation: sigenPulse 2.2s ease-in-out infinite;
}
.q-tooltip {
  background-color: #0f172a !important;
  border: 1px solid #334155 !important;
  color: #e2e8f0 !important;
  padding: 6px 10px !important;
  border-radius: 8px !important;
  font-size: 11px !important;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.5) !important;
}
</style>
"""


@dataclass
class UIState:
    main_content: Any = None
    sidebar_drawer: Any = None
    nav_buttons: Dict[str, Any] = field(default_factory=dict)
    active_nav: str = "dashboard"
    view_seq: int = 0

    # Dashboard refs
    on_dashboard: bool = False
    live_cards: Dict[str, Any] = field(default_factory=dict)
    live_sublabels: Dict[str, Any] = field(default_factory=dict)
    live_last_update: Any = None
    live_sankey: Any = None
    live_gauge: Any = None
    live_mix: Any = None
    live_bat_max_disch: Any = None
    live_bat_max_ch: Any = None
    period_charts: Tuple[Any, Any, Any] = (None, None, None)
    recent_flow_values: Deque[Tuple[float, float, float, float]] = field(default_factory=lambda: deque(maxlen=3))
    last_rendered_ts: Optional[str] = None
    last_period_refresh: float = 0.0

    # Charts refs
    on_charts: bool = False
    current_range_hours: int = 1
    smoothing: int = 0
    power_visible: Dict[str, bool] = field(default_factory=lambda: {"PV": True, "Battery": True, "Grid": True, "Load": True})
    charts_auto_refresh_enabled: bool = True
    chart_refresh_interval: int = 10
    last_chart_refresh_time: float = 0.0
    auto_status: Any = None
    plots: Dict[str, Any] = field(default_factory=lambda: {"power": None, "soc": None, "cost": None})
    active_charts_loader: Optional[Callable[..., Any]] = None
    active_smoothing_updater: Optional[Callable[[int], None]] = None

    # Root-level deferred init flags (prevents deleted-slot timer errors on nav)
    dashboard_period_defer: bool = False
    smoothing_defer: bool = False
    summary_defer: bool = False
    pending_summary_load: Optional[Callable[..., Any]] = None

    # Maintenance in-flight guard
    maintenance_running: bool = False


state = UIState()


def _page_header(title: str, subtitle: str) -> None:
    with ui.column().classes("gap-0.5"):
        ui.label(title).classes("text-2xl sm:text-3xl font-bold tracking-tight text-slate-50")
        ui.label(subtitle).classes("text-xs sm:text-sm text-slate-400")


def _set_active_nav(name: str) -> None:
    state.active_nav = name
    for key, btn in list(state.nav_buttons.items()):
        try:
            if key == name:
                btn.classes(add="sigen-nav-active", remove="sigen-nav-idle")
            else:
                btn.classes(add="sigen-nav-idle", remove="sigen-nav-active")
        except Exception:
            pass


def _reset_page(nav_name: str, *, is_dashboard: bool = False, is_charts: bool = False) -> int:
    state.view_seq += 1
    state.on_dashboard = is_dashboard
    state.on_charts = is_charts
    if not is_dashboard:
        state.period_charts = (None, None, None)
        state.last_rendered_ts = None
    if not is_charts:
        state.active_charts_loader = None
        state.active_smoothing_updater = None
    _set_active_nav(nav_name)
    if state.main_content is None:
        state.main_content = ui.column().classes("w-full")
    state.main_content.clear()
    return state.view_seq


async def refresh_period_energy_chart() -> None:
    """Refresh the three side-by-side period energy charts on the dashboard."""
    seq = state.view_seq
    try:
        if not state.on_dashboard:
            return
        pdata = await get_multi_period_summaries()
        if not state.on_dashboard or state.view_seq != seq:
            return
        figs = create_split_period_energy_charts(pdata)
        for ch, fig in zip(state.period_charts, figs):
            if ch is not None:
                try:
                    ch.update_figure(fig)
                except Exception:
                    pass
    except Exception:
        pass


async def charts_auto_tick() -> None:
    """Root-level auto-refresh tick for Charts page."""
    if not state.on_charts or state.active_charts_loader is None:
        return
    now = time.monotonic()
    if state.charts_auto_refresh_enabled and (now - state.last_chart_refresh_time >= state.chart_refresh_interval):
        state.last_chart_refresh_time = now
        try:
            await state.active_charts_loader(state.current_range_hours, from_auto=True)
            if state.auto_status and state.charts_auto_refresh_enabled:
                state.auto_status.set_text(
                    f"Auto-refreshing every {state.chart_refresh_interval}s • updated {get_local_now().strftime('%H:%M:%S')}"
                )
        except Exception:
            pass


def _run_deferred_inits() -> None:
    """Root-level 0.1s dispatcher for deferred page initializations."""
    if state.dashboard_period_defer:
        state.dashboard_period_defer = False
        if state.on_dashboard:
            try:
                asyncio.create_task(refresh_period_energy_chart())
            except Exception:
                pass
    if state.smoothing_defer:
        state.smoothing_defer = False
        if state.on_charts and state.active_smoothing_updater is not None:
            try:
                state.active_smoothing_updater(state.smoothing)
            except Exception:
                pass
    if state.summary_defer:
        state.summary_defer = False
        load_fn = state.pending_summary_load
        state.pending_summary_load = None
        if load_fn:
            try:
                asyncio.create_task(load_fn())
            except Exception:
                pass


def build_sidebar() -> None:
    """Build left nav drawer with per-client responsive Quasar behavior (<1024 starts collapsed,
    >=1024 starts docked open). Server-side model-value sync is detached so desktop and mobile
    clients never bleed drawer state into one another in NiceGUI script mode.
    """
    state.nav_buttons = {}
    drawer = (
        ui.left_drawer(top_corner=True, bottom_corner=True, value=False)
        .props(':breakpoint=1024 show-if-above :width=244')
        .classes("sigen-drawer")
    )
    drawer._props.pop("model-value", None)
    for lid, listener in list(drawer._event_listeners.items()):
        if getattr(listener, "type", "") in ("update:modelValue", "update:model-value"):
            drawer._event_listeners.pop(lid, None)

    state.sidebar_drawer = drawer
    drawer_id = drawer.id

    with drawer:
        with ui.column().classes("w-full h-full justify-between py-4 px-3 gap-0"):
            with ui.column().classes("w-full gap-1"):
                with ui.row().classes("w-full items-center gap-3 px-2.5 pt-1 pb-4"):
                    with ui.element("div").classes(
                        "w-9 h-9 rounded-xl flex items-center justify-center flex-none "
                        "bg-gradient-to-br from-sky-500/25 to-emerald-500/25 border border-sky-400/30"
                    ):
                        ui.icon("bolt").classes("text-xl text-sky-400")
                    with ui.column().classes("gap-0 leading-tight"):
                        ui.label("SigenStor").classes("text-lg font-bold tracking-tight text-slate-50 leading-tight")
                        ui.label("Energy Monitor").classes("text-[11px] font-medium text-slate-400 leading-tight")

                ui.element("div").classes("w-full h-px bg-slate-800/90 mb-3")

                nav_items = [
                    ("Dashboard", "dashboard", "space_dashboard"),
                    ("Charts", "charts", "show_chart"),
                    ("Summary", "summary", "summarize"),
                    ("Raw Data", "raw", "table_chart"),
                    ("Maintenance", "maintenance", "build"),
                    ("Settings", "settings", "settings"),
                ]

                async def async_nav_handler(name: str) -> None:
                    try:
                        if name == "dashboard":
                            show_dashboard()
                        elif name == "charts":
                            await show_charts()
                        elif name == "summary":
                            await show_summary()
                        elif name == "raw":
                            await show_raw_data()
                        elif name == "maintenance":
                            await show_maintenance()
                        elif name == "settings":
                            show_settings()
                    except Exception as nav_err:
                        logger.debug(f"nav handler ignored error for {name}: {nav_err}")

                close_mobile_js = (
                    f"() => {{ if (window.innerWidth < 1024) {{ "
                    f"const d = getElement({drawer_id}); if (d) d.hide(); }} }}"
                )

                for label, func_name, icon in nav_items:
                    initial_cls = "sigen-nav-active" if func_name == state.active_nav else "sigen-nav-idle"
                    btn = (
                        ui.button(
                            label,
                            icon=icon,
                            on_click=lambda n=func_name: asyncio.create_task(async_nav_handler(n)),
                        )
                        .props(f'flat no-caps align=left data-nav="{func_name}"')
                        .classes(f"w-full sigen-nav-btn {initial_cls}")
                    )
                    btn.on("click", js_handler=close_mobile_js)
                    state.nav_buttons[func_name] = btn

            with ui.column().classes("w-full px-2.5 pt-3 border-t border-slate-800/80 gap-0.5"):
                with ui.row().classes("items-center gap-1.5"):
                    ui.element("span").classes("w-2 h-2 rounded-full bg-emerald-400")
                    ui.label("Modbus TCP · Read-Only").classes("text-[11px] text-slate-400")


def update_live_dashboard() -> None:
    """Refresh live dashboard cards & plots; skips redundant Plotly redraws when timestamp is unchanged."""
    if not state.on_dashboard:
        return

    try:
        async def ensure_latest() -> None:
            row = await get_latest_reading()
            if row and row.get("soc") is not None:
                poller.latest_reading = Reading(
                    timestamp=row.get("timestamp") or datetime.now(timezone.utc).isoformat(),
                    soc=row.get("soc"),
                    pv_power=row.get("pv_power"),
                    battery_power=row.get("battery_power"),
                    grid_power=row.get("grid_power"),
                    load_power=row.get("load_power"),
                    grid_status=row.get("grid_status"),
                    battery_max_charge_power=row.get("battery_max_charge_power"),
                    battery_max_discharge_power=row.get("battery_max_discharge_power"),
                    battery_voltage=row.get("battery_voltage"),
                    inverter_temp=row.get("inverter_temp"),
                    raw=None,
                )

        r = poller.latest_reading
        needs_refresh = r is None
        if r is not None:
            try:
                age = (datetime.now(timezone.utc) - _parse_stored_ts(r.timestamp)).total_seconds()
                if age > 8:
                    needs_refresh = True
            except Exception:
                needs_refresh = True
        if needs_refresh:
            asyncio.create_task(ensure_latest())

        if r is None:
            return

        # Skip redundant redraws when the exact same reading was already rendered on this view
        if state.last_rendered_ts == r.timestamp:
            now = time.monotonic()
            if now - state.last_period_refresh >= 60:
                state.last_period_refresh = now
                asyncio.create_task(refresh_period_energy_chart())
            return

        state.last_rendered_ts = r.timestamp
        state.recent_flow_values.append((
            float(r.pv_power or 0.0),
            float(r.battery_power or 0.0),
            float(r.grid_power or 0.0),
            float(r.load_power or 0.0),
        ))
    except Exception:
        return

    try:
        cap = get_battery_capacity_kwh()
        if "soc" in state.live_cards:
            state.live_cards["soc"].set_text(f"{r.soc:.1f}%" if r.soc is not None else "—")
        if "soc" in state.live_sublabels:
            state.live_sublabels["soc"].set_text(
                f"{r.soc * cap / 100.0:.1f} / {cap:.0f} kWh" if r.soc is not None else "State of charge"
            )

        if "pv" in state.live_cards:
            state.live_cards["pv"].set_text(format_kw(r.pv_power))
        if "pv" in state.live_sublabels:
            state.live_sublabels["pv"].set_text("Generating" if (r.pv_power or 0.0) > 0.02 else "Standby")

        bp = r.battery_power or 0.0
        if "battery" in state.live_cards:
            arrow = "↑" if bp > 0.05 else ("↓" if bp < -0.05 else "→")
            bstr = "0.00" if abs(bp) < 0.005 else f"{bp:.2f}"
            state.live_cards["battery"].set_text(f"{bstr} kW {arrow}")
        if "battery" in state.live_sublabels:
            state.live_sublabels["battery"].set_text(
                "Charging" if bp > 0.05 else ("Discharging" if bp < -0.05 else "Idle")
            )

        gp = r.grid_power or 0.0
        if "grid" in state.live_cards:
            arrow = "↓" if gp > 0.05 else ("↑" if gp < -0.05 else "→")
            gstr = "0.00" if abs(gp) < 0.005 else f"{gp:.2f}"
            state.live_cards["grid"].set_text(f"{gstr} kW {arrow}")
        if "grid" in state.live_sublabels:
            state.live_sublabels["grid"].set_text(
                "Importing" if gp > 0.05 else ("Exporting" if gp < -0.05 else "Balanced")
            )

        if "load" in state.live_cards:
            state.live_cards["load"].set_text(format_kw(r.load_power))
        if "load" in state.live_sublabels:
            state.live_sublabels["load"].set_text("Current demand")

        if "status" in state.live_cards:
            state.live_cards["status"].set_text(status_badge(r.grid_status))
        if "status" in state.live_sublabels:
            state.live_sublabels["status"].set_text("Grid tie healthy" if r.grid_status == 0 else "Check grid state")

        if state.live_last_update:
            state.live_last_update.set_text(
                f"Last update: {_parse_stored_ts(r.timestamp).astimezone().strftime('%H:%M:%S')}"
            )
    except Exception:
        pass

    try:
        if state.live_sankey is not None:
            n = len(state.recent_flow_values)
            if n:
                avg_pv = sum(v[0] for v in state.recent_flow_values) / n
                avg_bat = sum(v[1] for v in state.recent_flow_values) / n
                avg_grd = sum(v[2] for v in state.recent_flow_values) / n
                avg_lod = sum(v[3] for v in state.recent_flow_values) / n
            else:
                avg_pv, avg_bat, avg_grd, avg_lod = r.pv_power or 0, r.battery_power or 0, r.grid_power or 0, r.load_power or 0
            state.live_sankey.update_figure(create_sankey_figure(avg_pv, avg_bat, avg_grd, avg_lod))
    except Exception:
        pass

    try:
        if state.live_gauge is not None:
            state.live_gauge.update_figure(make_soc_gauge(r.soc or 0.0))
        if state.live_mix is not None:
            state.live_mix.update_figure(make_mix_donut(r.pv_power, r.battery_power, r.grid_power, r.load_power))
        if state.live_bat_max_disch is not None:
            md = r.battery_max_discharge_power
            state.live_bat_max_disch.set_text(f"{md:.2f}" if md is not None else "—")
        if state.live_bat_max_ch is not None:
            mc = r.battery_max_charge_power
            state.live_bat_max_ch.set_text(f"{mc:.2f}" if mc is not None else "—")
    except Exception:
        pass

    try:
        now = time.monotonic()
        if now - state.last_period_refresh >= 60:
            state.last_period_refresh = now
            asyncio.create_task(refresh_period_energy_chart())
    except Exception:
        pass


def show_dashboard() -> None:
    """Main real-time dashboard view."""
    _reset_page("dashboard", is_dashboard=True)
    state.live_cards.clear()
    state.live_sublabels.clear()
    state.last_rendered_ts = None

    cap_kwh = get_battery_capacity_kwh()

    with state.main_content:
        with ui.column().classes("w-full max-w-[1600px] mx-auto px-4 sm:px-6 py-5 gap-5"):
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                _page_header("Real-time Dashboard", "Live inverter telemetry & energy distribution")
                with ui.row().classes(
                    "items-center gap-2.5 px-3 py-1.5 rounded-full "
                    "bg-slate-900/80 border border-slate-700/70"
                ):
                    ui.element("span").classes("w-2 h-2 rounded-full bg-emerald-400 sigen-pulse")
                    ui.label("LIVE").classes("text-[11px] font-bold tracking-wider text-emerald-400")
                    ui.element("span").classes("w-px h-3.5 bg-slate-700")
                    state.live_last_update = ui.label("Last update: —").classes("text-xs text-slate-300 value-num")

            # KPI Cards
            with ui.element("div").classes("grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-6 gap-3 w-full"):
                def make_card(title: str, icon: str, key: str, accent_hex: str, icon_bg: str, icon_text: str, sub_default: str) -> None:
                    with ui.element("div").classes(
                        "sigen-card sigen-kpi-card p-3.5 flex flex-col justify-between gap-3 relative overflow-hidden"
                    ):
                        ui.element("div").style(
                            f"position:absolute; top:0; left:0; right:0; height:2px; "
                            f"background: linear-gradient(90deg, {accent_hex}, transparent 90%);"
                        )
                        with ui.row().classes("w-full items-center justify-between gap-1.5 flex-nowrap"):
                            ui.label(title).classes("text-xs font-medium text-slate-400 tracking-wide truncate")
                            with ui.element("div").classes(f"w-7 h-7 rounded-lg flex items-center justify-center flex-none {icon_bg}"):
                                ui.icon(icon).classes(f"text-base {icon_text}")
                        with ui.column().classes("gap-0.5"):
                            val_label = ui.label("—").classes("text-xl sm:text-2xl font-bold leading-tight text-slate-50 value-num whitespace-nowrap")
                            sub_label = ui.label(sub_default).classes("text-[11px] text-slate-400 leading-tight")
                        state.live_cards[key] = val_label
                        state.live_sublabels[key] = sub_label

                make_card("Battery SOC", "battery_charging_full", "soc", "#06b6d4", "bg-cyan-500/15", "text-cyan-400", "State of charge")
                make_card("PV Power", "wb_sunny", "pv", "#f59e0b", "bg-amber-500/15", "text-amber-400", "Solar generation")
                make_card("Battery", "battery_std", "battery", "#10b981", "bg-emerald-500/15", "text-emerald-400", "Idle")
                make_card("Grid", "electrical_services", "grid", "#3b82f6", "bg-blue-500/15", "text-blue-400", "Balanced")
                make_card("House Load", "home", "load", "#f97316", "bg-orange-500/15", "text-orange-400", "Current demand")
                make_card("System Status", "power", "status", "#94a3b8", "bg-slate-500/15", "text-slate-300", "Grid tie")

            # Energy Flow
            with ui.element("div").classes("sigen-card p-4 w-full"):
                with ui.row().classes("w-full items-center justify-between flex-wrap gap-2 mb-1"):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("swap_horiz").classes("text-lg text-sky-400")
                        ui.label("Energy Flow").classes("text-base sm:text-lg font-semibold text-slate-100 section-title")
                        ui.label("Mean of last 3 readings").classes(
                            "text-[11px] px-2 py-0.5 rounded-full bg-slate-800/90 text-slate-400 border border-slate-700/60"
                        )
                    ui.label("+ charge / import · − discharge / export").classes("text-[11px] text-slate-500")
                state.live_sankey = ui.plotly(create_sankey_figure(0, 0, 0, 0)).classes("w-full")

            # Battery Gauge + Load Mix
            with ui.element("div").classes("grid grid-cols-1 lg:grid-cols-2 gap-4 w-full"):
                with ui.element("div").classes("sigen-card p-4 flex flex-col justify-between"):
                    with ui.row().classes("w-full items-center justify-between mb-1"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("battery_5_bar").classes("text-lg text-emerald-400")
                            ui.label("Battery State of Charge").classes("text-base font-semibold text-slate-100")
                        ui.label(f"{cap_kwh:.1f} kWh pack").classes(
                            "text-[11px] px-2 py-0.5 rounded-full bg-slate-800/90 text-slate-400 border border-slate-700/60"
                        )
                    state.live_gauge = ui.plotly(make_soc_gauge(0)).classes("w-full")
                    with ui.row().classes("w-full items-center justify-center gap-3 pt-2 border-t border-slate-800/80 flex-wrap"):
                        with ui.row().classes("items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-900/70 border border-slate-800"):
                            ui.label("Max disch").classes("text-[11px] text-slate-400")
                            state.live_bat_max_disch = ui.label("—").classes("font-mono text-slate-100 text-xs font-semibold value-num")
                            ui.label("kW").classes("text-[11px] text-slate-500")
                        with ui.row().classes("items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-900/70 border border-slate-800"):
                            ui.label("Max ch").classes("text-[11px] text-slate-400")
                            state.live_bat_max_ch = ui.label("—").classes("font-mono text-slate-100 text-xs font-semibold value-num")
                            ui.label("kW").classes("text-[11px] text-slate-500")

                with ui.element("div").classes("sigen-card p-4 flex flex-col justify-between"):
                    with ui.row().classes("w-full items-center justify-between mb-1"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("donut_large").classes("text-lg text-amber-400")
                            ui.label("Load Supply Mix").classes("text-base font-semibold text-slate-100")
                        ui.label("Live share").classes(
                            "text-[11px] px-2 py-0.5 rounded-full bg-slate-800/90 text-slate-400 border border-slate-700/60"
                        )
                    state.live_mix = ui.plotly(make_mix_donut(0, 0, 0, 0)).classes("w-full")

            # Energy by Period (3 independent-scale cards)
            with ui.column().classes("w-full gap-2.5"):
                with ui.row().classes("w-full items-center justify-between"):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("bar_chart").classes("text-lg text-sky-400")
                        ui.label("Energy by Period (kWh)").classes("text-base sm:text-lg font-semibold text-slate-100 section-title")
                    ui.label("Independent y-axis per group").classes("text-[11px] text-slate-500")

                with ui.element("div").classes("grid grid-cols-1 md:grid-cols-3 gap-4 w-full"):
                    with ui.element("div").classes("sigen-card p-3.5"):
                        p1 = ui.plotly(create_period_energy_chart([], title="Today + Yesterday")).classes("w-full")
                    with ui.element("div").classes("sigen-card p-3.5"):
                        p2 = ui.plotly(create_period_energy_chart([], title="Week + Month")).classes("w-full")
                    with ui.element("div").classes("sigen-card p-3.5"):
                        p3 = ui.plotly(create_period_energy_chart([], title="Year")).classes("w-full")
                    state.period_charts = (p1, p2, p3)

            state.dashboard_period_defer = True
            if poller.latest_reading:
                try:
                    update_live_dashboard()
                except Exception:
                    pass

            ui.label("Data is polled in background and saved to SQLite. Charts update automatically.").classes("text-xs text-slate-500")


async def show_charts() -> None:
    """Historical charts view."""
    seq = _reset_page("charts", is_charts=True)

    cfg = load_config()
    state.current_range_hours = 1
    state.power_visible = cfg.get("power_visible", {"PV": True, "Battery": True, "Grid": True, "Load": True}).copy()
    state.smoothing = int(cfg.get("smoothing", 0))
    state.charts_auto_refresh_enabled = bool(cfg.get("auto_refresh_enabled", True))
    interval = int(cfg.get("auto_refresh_interval", 10))
    state.chart_refresh_interval = interval if interval in REFRESH_INTERVAL_OPTIONS else 10
    state.plots = {"power": None, "soc": None, "cost": None}

    ranges = [
        ("Last 1h", 1),
        ("Last 6h", 6),
        ("Last 24h", 24),
        ("Last 7 days", 24 * 7),
        ("Last 30 days", 24 * 30),
    ]
    period_buttons: Dict[int, Any] = {}
    smoothing_buttons: Dict[int, Any] = {}
    chart_container: Any = None
    pause_btn: Any = None

    with state.main_content:
        with ui.column().classes("w-full max-w-[1600px] mx-auto px-4 sm:px-6 py-5 gap-4"):
            _page_header("Historical Charts", "Power flows, battery state of charge & estimated net grid cost")

            def update_active_button(active_hours: int) -> None:
                for h, btn in period_buttons.items():
                    if h == active_hours:
                        btn.props(remove="outline color").props("color=primary size=sm no-caps")
                        btn.classes(remove="border-primary text-primary")
                    else:
                        btn.props(remove="color").props("outline color=primary size=sm no-caps")
                        btn.classes("border-primary text-primary")

            def update_smoothing_buttons(active_smoothing: int) -> None:
                for s, btn in list(smoothing_buttons.items()):
                    try:
                        spec = smoothing_button_props(s, active_smoothing)
                        btn.props(remove="color outline")
                        btn.props(spec["props"])
                        btn.props(spec["data"])
                        if spec["classes"]:
                            btn.classes(spec["classes"])
                        else:
                            btn.classes(remove="border-primary text-primary")
                    except Exception:
                        pass

            async def load_and_render(hours: int, from_auto: bool = False) -> None:
                try:
                    rows = await get_composite_readings(hours)
                    if not state.on_charts or state.view_seq != seq:
                        return

                    if state.smoothing > 1:
                        rows = smooth_rows(rows, state.smoothing)

                    fig1 = create_power_chart(rows, f"Power (last {hours}h)", visible=state.power_visible)
                    fig2 = create_soc_chart(rows)
                    buy, sell = get_current_prices_pln()
                    cfig = create_cost_chart(rows, buy, sell)

                    if state.plots["power"] is None:
                        chart_container.clear()
                        with chart_container:
                            with ui.element("div").classes("sigen-card p-4 w-full"):
                                state.plots["power"] = ui.plotly(fig1).classes("w-full")
                            with ui.element("div").classes("sigen-card p-4 w-full"):
                                state.plots["soc"] = ui.plotly(fig2).classes("w-full")
                            if cfig:
                                with ui.element("div").classes("sigen-card p-4 w-full"):
                                    state.plots["cost"] = ui.plotly(cfig).classes("w-full")
                    else:
                        state.plots["power"].update_figure(fig1)
                        state.plots["soc"].update_figure(fig2)
                        if cfig and state.plots.get("cost"):
                            state.plots["cost"].update_figure(cfig)
                        elif cfig and not state.plots.get("cost"):
                            with chart_container:
                                with ui.element("div").classes("sigen-card p-4 w-full"):
                                    state.plots["cost"] = ui.plotly(cfig).classes("w-full")

                    if not from_auto and state.auto_status:
                        if state.charts_auto_refresh_enabled:
                            state.auto_status.set_text(
                                f"Auto-refreshing every {state.chart_refresh_interval}s — preset period active"
                            )
                        else:
                            state.auto_status.set_text("Auto-refresh PAUSED — use Refresh or range buttons to update")
                    update_active_button(state.current_range_hours)
                    update_smoothing_buttons(state.smoothing)
                except Exception:
                    pass

            state.active_charts_loader = load_and_render
            state.active_smoothing_updater = update_smoothing_buttons

            # Controls card
            with ui.element("div").classes("sigen-card p-4 w-full flex flex-col gap-3"):
                with ui.row().classes("w-full gap-2 items-center flex-wrap"):
                    for label, hours in ranges:
                        def make_handler(h: int = hours):
                            async def hnd():
                                state.current_range_hours = h
                                await load_and_render(h)
                            return hnd
                        period_buttons[hours] = ui.button(label, on_click=make_handler()).props("size=sm no-caps")

                    ui.separator().props("vertical").classes("mx-1 h-6 bg-slate-700")

                    refresh_input = ui.select(
                        options=REFRESH_INTERVAL_OPTIONS,
                        value=state.chart_refresh_interval,
                        label="Auto-refresh (s)",
                    ).props("dense outlined dark").classes("w-36")

                    def apply_refresh_period() -> None:
                        try:
                            val = max(2, int(refresh_input.value))
                            state.chart_refresh_interval = val
                            c = load_config()
                            c["auto_refresh_interval"] = val
                            save_config(c)
                            if state.auto_status:
                                state.auto_status.set_text(f"Auto-refreshing every {val}s — will take effect on next tick")
                        except Exception:
                            pass

                    ui.button("Apply", on_click=apply_refresh_period).props("size=sm no-caps color=primary")

                    def toggle_auto_refresh() -> None:
                        state.charts_auto_refresh_enabled = not state.charts_auto_refresh_enabled
                        c = load_config()
                        c["auto_refresh_enabled"] = state.charts_auto_refresh_enabled
                        save_config(c)
                        if pause_btn:
                            pause_btn.set_text(
                                "▶ Resume Auto-Refresh" if not state.charts_auto_refresh_enabled else "⏸ Pause Auto-Refresh"
                            )
                        if state.auto_status:
                            if state.charts_auto_refresh_enabled:
                                state.last_chart_refresh_time = time.monotonic()
                                state.auto_status.set_text(
                                    f"Auto-refreshing every {state.chart_refresh_interval}s — preset period active"
                                )
                            else:
                                state.auto_status.set_text("Auto-refresh PAUSED — use Refresh or range buttons to update")

                    initial_pause_text = (
                        "▶ Resume Auto-Refresh" if not state.charts_auto_refresh_enabled else "⏸ Pause Auto-Refresh"
                    )
                    pause_btn = ui.button(initial_pause_text, on_click=toggle_auto_refresh).props("size=sm outline no-caps color=primary")

                    async def do_refresh() -> None:
                        await load_and_render(state.current_range_hours)

                    ui.button("Refresh Charts", on_click=do_refresh, icon="refresh").props("size=sm no-caps color=primary")

                update_active_button(state.current_range_hours)

                ui.element("div").classes("w-full h-px bg-slate-800/80")

                with ui.row().classes("w-full gap-2 items-center flex-wrap"):
                    ui.label("Power:").classes("text-xs font-medium text-slate-400 mr-1")
                    for name, color in [("PV", "#f59e0b"), ("Battery", "#10b981"), ("Grid", "#38bdf8"), ("Load", "#fb923c")]:
                        def make_toggle(n: str = name, c: str = color):
                            async def on_change(e):
                                state.power_visible[n] = bool(e.value)
                                cfg_now = load_config()
                                cfg_now["power_visible"] = dict(state.power_visible)
                                save_config(cfg_now)
                                await load_and_render(state.current_range_hours)
                            with ui.row().classes("items-center gap-0.5 px-2 py-0.5 rounded-lg bg-slate-900/60 border border-slate-800"):
                                ui.html(f'<span style="color:{c}; font-weight:bold; font-size:12px;">●</span>')
                                ui.switch(n, value=state.power_visible.get(n, True), on_change=on_change).props("dense size=sm")
                        make_toggle()

                    with ui.row().classes("ml-auto gap-1.5 items-center flex-wrap"):
                        ui.label("Smoothing:").classes("text-xs text-slate-400 mr-0.5")
                        for label, s in [("No smoothing", 0), ("3 last", 3), ("5 last", 5)]:
                            def make_s_handler(sm: int = s):
                                async def hnd():
                                    state.smoothing = sm
                                    cfg_now = load_config()
                                    cfg_now["smoothing"] = sm
                                    save_config(cfg_now)
                                    await load_and_render(state.current_range_hours)
                                return hnd
                            spec = smoothing_button_props(s, state.smoothing)
                            btn = ui.button(label, on_click=make_s_handler()).props(spec["props"]).props(spec["data"])
                            if spec["classes"]:
                                btn.classes(spec["classes"])
                            smoothing_buttons[s] = btn

                state.auto_status = ui.label(
                    f"Auto-refreshing every {state.chart_refresh_interval}s"
                    if state.charts_auto_refresh_enabled
                    else "Auto-refresh PAUSED — use Refresh or range buttons to update"
                ).classes("text-xs text-emerald-400")

            update_smoothing_buttons(state.smoothing)
            state.smoothing_defer = True
            chart_container = ui.column().classes("w-full gap-4")

            await load_and_render(state.current_range_hours)


async def show_summary() -> None:
    """Energy summaries view — unified with Dashboard period boundaries."""
    seq = _reset_page("summary")

    with state.main_content:
        with ui.column().classes("w-full max-w-[1600px] mx-auto px-4 sm:px-6 py-5 gap-5"):
            _page_header("Energy Summaries", "Aggregated generation, consumption, self-sufficiency & tariff estimates")

            summary_container = ui.column().classes("w-full gap-4")
            with summary_container:
                ui.label("Loading summaries…").classes("text-sm text-slate-400")

            async def load_all() -> None:
                raw_summaries = await get_multi_period_summaries()
                if state.view_seq != seq:
                    return
                buy_pln, sell_pln = get_current_prices_pln()
                try:
                    summary_container.clear()
                except Exception:
                    return
                try:
                    with summary_container:
                        for raw_label, summary in raw_summaries:
                            name = SUMMARY_LABEL_MAP.get(raw_label, raw_label)
                            with ui.element("div").classes("sigen-card p-5 w-full flex flex-col gap-3.5"):
                                display_name = name
                                ds = summary.get("data_start")
                                if ds:
                                    try:
                                        ds_loc = ds.astimezone(get_local_tz()) if getattr(ds, "tzinfo", None) else ds
                                        display_name = f"{name} (since {ds_loc.strftime('%Y-%m-%d')})"
                                    except Exception:
                                        display_name = f"{name} (since {ds.strftime('%Y-%m-%d')})"

                                def add_hint(text: str):
                                    q = ui.html(
                                        '<div style="margin-left:4px;width:14px;height:14px;display:inline-flex;'
                                        'align-items:center;justify-content:center;font-size:9px;font-weight:700;'
                                        'border-radius:9999px;background:rgba(15,23,42,0.9);border:1px solid #475569;'
                                        'color:#cbd5e1;cursor:help;">?</div>'
                                    )
                                    q.tooltip(text)
                                    return q

                                with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                                    ui.label(display_name).classes("text-lg font-semibold text-sky-400")
                                    with ui.row().classes(
                                        "items-center gap-1 px-3 py-1 rounded-full "
                                        "bg-emerald-500/15 border border-emerald-500/30"
                                    ):
                                        ui.label(f"♻️ Self: {summary['self_sufficiency_pct']:.2f}%").classes(
                                            "text-xs font-semibold text-emerald-300 value-num"
                                        )
                                        add_hint("Self-sufficiency: % of household load covered without grid import. Formula: (1 − Grid import / Load) × 100.")

                                with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5 w-full"):
                                    metrics = [
                                        (f"☀️ PV: {summary['pv']:.2f} kWh", "Total solar energy produced (kWh) — gap-capped trapezoidal integration.", "text-amber-300"),
                                        (f"🔋 Bat used: {summary['battery_discharge']:.2f} kWh", "Total energy discharged from battery (kWh).", "text-emerald-300"),
                                        (f"🔋 Bat charged: {summary['battery_charge']:.2f} kWh", "Total energy charged into battery (kWh).", "text-cyan-300"),
                                        (f"⬇️ Grid in: {summary['grid_import']:.2f} kWh", "Total energy imported from the grid (kWh).", "text-sky-300"),
                                        (f"⬆️ Grid out: {summary['grid_export']:.2f} kWh", "Total energy exported to the grid (kWh).", "text-rose-300"),
                                        (f"🏠 Load: {summary['load']:.2f} kWh", "Total household consumption (kWh).", "text-orange-300"),
                                    ]
                                    for text_val, tip, color_cls in metrics:
                                        with ui.row().classes(
                                            "items-center justify-between gap-2 px-3 py-2 rounded-lg "
                                            "bg-slate-900/70 border border-slate-800/90 flex-nowrap"
                                        ):
                                            ui.label(text_val).classes(f"text-xs sm:text-sm font-medium value-num whitespace-nowrap {color_cls}")
                                            add_hint(tip)

                                cost = round(summary["grid_import"] * buy_pln, 2)
                                revenue = round(summary["grid_export"] * sell_pln, 2)
                                net = round(cost - revenue, 2)
                                net_cls = "text-emerald-400" if net <= 0 else "text-slate-300"
                                with ui.row().classes("items-center justify-between pt-2 border-t border-slate-800/80 flex-wrap gap-2"):
                                    with ui.row().classes("items-center gap-1"):
                                        ui.label(
                                            f"💰 Est. cost {cost:.2f} PLN • revenue {revenue:.2f} PLN • net {net:+.2f} PLN"
                                        ).classes(f"text-xs font-medium value-num {net_cls}")
                                        add_hint("Cost = Grid import × buy price. Revenue = Grid export × sell price. Net cost = cost − revenue (negative means net credit).")
                except Exception as render_err:
                    logger.debug(f"summary content render skipped (client stale): {render_err}")

            state.pending_summary_load = load_all
            state.summary_defer = True


async def show_raw_data() -> None:
    """Raw telemetry table + CSV export."""
    seq = _reset_page("raw")

    with state.main_content:
        with ui.column().classes("w-full max-w-[1600px] mx-auto px-4 sm:px-6 py-5 gap-4"):
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                _page_header("Raw Measurements", "Latest 300 telemetry samples stored in SQLite")
                actions_row = ui.row().classes("gap-2")

            table_container = ui.element("div").classes("sigen-card p-3 w-full overflow-x-auto")

            async def load_table() -> None:
                rows = await get_recent_raw(300)
                if state.view_seq != seq:
                    return
                table_container.clear()
                if not rows:
                    with table_container:
                        ui.label("No data yet.").classes("text-slate-400 p-4")
                    return

                has_voltage = any(r.get("battery_voltage") is not None for r in rows)
                has_temp = any(r.get("inverter_temp") is not None for r in rows)

                columns = [
                    {"name": "timestamp", "label": "Timestamp", "field": "timestamp", "sortable": True, "align": "left"},
                    {"name": "soc", "label": "SOC %", "field": "soc", "sortable": True},
                    {"name": "pv_power", "label": "PV kW", "field": "pv_power", "sortable": True},
                    {"name": "battery_power", "label": "Battery kW", "field": "battery_power", "sortable": True},
                    {"name": "grid_power", "label": "Grid kW", "field": "grid_power", "sortable": True},
                    {"name": "load_power", "label": "Load kW", "field": "load_power", "sortable": True},
                    {"name": "grid_status", "label": "Status", "field": "grid_status"},
                ]
                if has_voltage:
                    columns.append({"name": "battery_voltage", "label": "Bat V", "field": "battery_voltage", "sortable": True})
                if has_temp:
                    columns.append({"name": "inverter_temp", "label": "Temp °C", "field": "inverter_temp", "sortable": True})

                formatted = []
                for idx, r in enumerate(rows):
                    fr: Dict[str, Any] = {
                        "id": r.get("id", idx),
                        "timestamp": r.get("timestamp"),
                        "soc": round(float(r["soc"]), 1) if r.get("soc") is not None else None,
                        "pv_power": round(float(r["pv_power"]), 3) if r.get("pv_power") is not None else None,
                        "battery_power": round(float(r["battery_power"]), 3) if r.get("battery_power") is not None else None,
                        "grid_power": round(float(r["grid_power"]), 3) if r.get("grid_power") is not None else None,
                        "load_power": round(float(r["load_power"]), 3) if r.get("load_power") is not None else None,
                        "grid_status": r.get("grid_status"),
                    }
                    if has_voltage:
                        fr["battery_voltage"] = round(float(r["battery_voltage"]), 1) if r.get("battery_voltage") is not None else None
                    if has_temp:
                        fr["inverter_temp"] = round(float(r["inverter_temp"]), 1) if r.get("inverter_temp") is not None else None
                    if fr.get("timestamp"):
                        try:
                            fr["timestamp"] = _parse_stored_ts(fr["timestamp"]).astimezone().strftime("%Y-%m-%d %H:%M:%S")
                        except Exception:
                            pass
                    formatted.append(fr)

                with table_container:
                    ui.table(columns=columns, rows=formatted, row_key="id", pagination=25).props("flat dark dense").classes("w-full sigen-table")

            async def do_export_csv() -> None:
                rows = await get_recent_raw(10000)
                if not rows:
                    ui.notify("No data to export", type="warning")
                    return
                output = StringIO()
                fields = [
                    "timestamp", "soc", "pv_power", "battery_power", "grid_power",
                    "load_power", "grid_status", "battery_voltage", "inverter_temp",
                ]
                writer = csv.DictWriter(output, fieldnames=fields)
                writer.writeheader()
                for r in rows:
                    writer.writerow({k: r.get(k) for k in fields})
                ui.download(output.getvalue().encode("utf-8"), "sigenstor_data.csv", "text/csv")
                ui.notify("CSV exported", type="positive")

            with actions_row:
                ui.button("Export CSV", on_click=do_export_csv, icon="download").props("color=primary no-caps size=sm")
                ui.button("Refresh", on_click=lambda: asyncio.create_task(load_table()), icon="refresh").props("outline color=primary no-caps size=sm")

            await load_table()


async def show_maintenance() -> None:
    """Maintenance & aggregation history view."""
    seq = _reset_page("maintenance")

    with state.main_content:
        with ui.column().classes("w-full max-w-[1600px] mx-auto px-4 sm:px-6 py-5 gap-5"):
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                _page_header("Maintenance & Aggregation History", "Incremental daily energy & coarse power downsampling status")
                buttons_container = ui.row().classes("gap-2")

            status_container = ui.element("div").classes("sigen-card p-4 w-full flex flex-wrap gap-2.5 items-center")
            runs_container = ui.element("div").classes("sigen-card p-4 w-full flex flex-col gap-3")
            chart_container = ui.element("div").classes("sigen-card p-4 w-full flex flex-col gap-2")

            force_btn: Any = None

            async def load_maintenance_data() -> None:
                runs = await get_aggregation_runs(100)
                if state.view_seq != seq:
                    return

                status_container.clear()
                with status_container:
                    if runs:
                        last = runs[0]
                        last_time = last.get("run_timestamp", "")
                        try:
                            last_dt = _parse_stored_ts(last_time).astimezone()
                            last_str = last_dt.strftime("%Y-%m-%d %H:%M:%S")
                        except Exception:
                            last_str = last_time
                        duration = last.get("duration_seconds", 0) or 0
                        processed = last.get("rows_processed", 0) or 0
                        buckets = last.get("buckets_created", 0) or 0
                        stat = last.get("status", "success")

                        ui.badge(f"Last run: {last_str}", color="primary").classes("px-2.5 py-1 text-xs")
                        ui.badge(f"Duration: {duration:.2f}s", color="secondary").classes("px-2.5 py-1 text-xs")
                        ui.badge(f"Rows: {processed}", color="info").classes("px-2.5 py-1 text-xs")
                        ui.badge(f"Buckets: {buckets}", color="info").classes("px-2.5 py-1 text-xs")
                        stat_color = "positive" if stat == "success" else ("warning" if stat == "partial_error" else "negative")
                        ui.badge(f"Status: {stat}", color=stat_color).classes("px-2.5 py-1 text-xs")

                        try:
                            age_h = (datetime.now(timezone.utc) - _parse_stored_ts(last_time)).total_seconds() / 3600
                            health = "Healthy" if age_h < 2 else "Stale"
                            hcolor = "positive" if age_h < 2 else "warning"
                            ui.badge(f"Health: {health} (age {age_h:.1f}h)", color=hcolor).classes("px-2.5 py-1 text-xs")
                        except Exception:
                            pass
                    else:
                        ui.badge("No runs recorded yet", color="warning").classes("px-2.5 py-1 text-xs")

                runs_container.clear()
                with runs_container:
                    ui.label("Recent Aggregation Runs").classes("text-lg font-semibold text-slate-100")
                    if not runs:
                        ui.label("No aggregation runs logged yet.").classes("text-slate-400")
                    else:
                        columns = [
                            {"name": "run_timestamp", "label": "Run Time", "field": "run_timestamp", "sortable": True, "align": "left"},
                            {"name": "duration_seconds", "label": "Duration (s)", "field": "duration_seconds"},
                            {"name": "rows_processed", "label": "Rows Processed", "field": "rows_processed"},
                            {"name": "buckets_created", "label": "Agg rows (power_agg)", "field": "buckets_created"},
                            {"name": "status", "label": "Status", "field": "status"},
                            {"name": "error_message", "label": "Error", "field": "error_message"},
                        ]
                        formatted = []
                        for idx, r in enumerate(runs):
                            ts_str = r.get("run_timestamp")
                            if ts_str:
                                try:
                                    ts_str = _parse_stored_ts(ts_str).astimezone().strftime("%Y-%m-%d %H:%M:%S")
                                except Exception:
                                    pass
                            formatted.append({
                                "id": r.get("id", idx),
                                "run_timestamp": ts_str,
                                "duration_seconds": r.get("duration_seconds"),
                                "rows_processed": r.get("rows_processed"),
                                "buckets_created": r.get("buckets_created"),
                                "status": r.get("status"),
                                "error_message": r.get("error_message") or "",
                            })
                        ui.table(columns=columns, rows=formatted, row_key="id", pagination=20).props("flat dark dense").classes("w-full sigen-table")

                chart_container.clear()
                with chart_container:
                    ui.label("Aggregation Activity Over Time").classes("text-lg font-semibold text-slate-100")
                    if len(runs) < 2:
                        ui.label("Need more runs for a chart.").classes("text-slate-400 text-sm")
                    else:
                        try:
                            ui.plotly(create_maintenance_chart(runs)).classes("w-full")
                        except Exception as chart_err:
                            ui.label(f"Chart error: {chart_err}").classes("text-red-400")

            async def force_run() -> None:
                if state.maintenance_running:
                    ui.notify("Aggregation run already in progress", type="warning")
                    return
                state.maintenance_running = True
                if force_btn:
                    force_btn.disable()
                ui.notify("Forcing aggregation run (raw data preserved)...", type="info")
                try:
                    await aggregate_old_data()
                    ui.notify("Aggregation completed. (raw input untouched)", type="positive")
                    await load_maintenance_data()
                except Exception as e:
                    ui.notify(f"Force run failed: {e}", type="negative")
                finally:
                    state.maintenance_running = False
                    if force_btn:
                        try:
                            force_btn.enable()
                        except Exception:
                            pass

            with buttons_container:
                ui.button("Refresh", on_click=lambda: asyncio.create_task(load_maintenance_data()), icon="refresh").props("size=sm no-caps color=primary")
                force_btn = ui.button("Force Run Now", on_click=force_run, icon="play_arrow").props("size=sm outline no-caps color=primary")

            await load_maintenance_data()


def show_settings() -> None:
    """Configuration & Modbus register map view."""
    _reset_page("settings")

    with state.main_content:
        with ui.column().classes("w-full max-w-[880px] mx-auto px-4 sm:px-6 py-5 gap-5"):
            _page_header("Settings", "Modbus TCP connection, polling cadence, battery capacity & tariff rates")

            cfg = load_config()

            with ui.element("div").classes("sigen-card p-5 w-full flex flex-col gap-4"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("lan").classes("text-lg text-sky-400")
                    ui.label("Modbus TCP Connection").classes("text-base font-semibold text-slate-100")

                with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-3 gap-3 w-full"):
                    ip = ui.input("SigenStor IP", value=cfg["ip"]).props("outlined dense dark")
                    port = ui.number("Port", value=cfg["port"], min=1, max=65535).props("outlined dense dark")
                    slave = ui.number("Slave ID", value=cfg["slave_id"], min=1, max=247).props("outlined dense dark")

                with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-2 gap-3 w-full"):
                    interval = ui.number("Poll interval (s)", value=cfg["poll_interval"], min=2, max=300).props("outlined dense dark")
                    bat_cap = ui.number("Battery capacity (kWh)", value=cfg.get("battery_capacity_kwh", 18.0), min=0.1, step=0.1).props("outlined dense dark")

            with ui.element("div").classes("sigen-card p-5 w-full flex flex-col gap-4"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("payments").classes("text-lg text-emerald-400")
                    ui.label("Electricity Tariff").classes("text-base font-semibold text-slate-100")

                with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-2 gap-3 w-full"):
                    buy_price = ui.number("Buy price (grosze/kWh)", value=cfg.get("buy_price_grosze", 75), min=0, step=1).props("outlined dense dark")
                    sell_price = ui.number("Sell price (grosze/kWh)", value=cfg.get("sell_price_grosze", 35), min=0, step=1).props("outlined dense dark")

                ui.label("Tip: Prices in grosze (1 PLN = 100 grosze). Battery capacity is usable kWh.").classes("text-xs text-slate-400")

            def _parse_settings() -> Optional[Dict[str, Any]]:
                ip_val = (ip.value or "").strip()
                if not ip_val:
                    ui.notify("SigenStor IP cannot be empty", type="negative")
                    return None
                try:
                    port_val = int(port.value)
                    slave_val = int(slave.value)
                    interval_val = int(interval.value)
                    buy_val = int(buy_price.value)
                    sell_val = int(sell_price.value)
                    cap_val = float(bat_cap.value)
                except (TypeError, ValueError):
                    ui.notify("All numeric settings must be valid numbers", type="negative")
                    return None
                if not (1 <= port_val <= 65535):
                    ui.notify("Port must be between 1 and 65535", type="negative")
                    return None
                if not (1 <= slave_val <= 247):
                    ui.notify("Slave ID must be between 1 and 247", type="negative")
                    return None
                if not (2 <= interval_val <= 300):
                    ui.notify("Poll interval must be between 2 and 300 seconds", type="negative")
                    return None
                if cap_val <= 0:
                    ui.notify("Battery capacity must be greater than 0 kWh", type="negative")
                    return None
                if buy_val < 0 or sell_val < 0:
                    ui.notify("Electricity prices cannot be negative", type="negative")
                    return None
                return {
                    "ip": ip_val,
                    "port": port_val,
                    "slave_id": slave_val,
                    "poll_interval": interval_val,
                    "buy_price_grosze": buy_val,
                    "sell_price_grosze": sell_val,
                    "battery_capacity_kwh": cap_val,
                }

            async def test_conn() -> None:
                parsed = _parse_settings()
                if not parsed:
                    return
                test_client = SigenModbusClient(parsed["ip"], parsed["port"], parsed["slave_id"])
                ok, msg = await test_client.test_connection()
                ui.notify(msg, type="positive" if ok else "negative", position="top")

            async def save_and_apply() -> None:
                parsed = _parse_settings()
                if not parsed:
                    return
                updated = load_config()
                updated.update(parsed)
                updated["enabled"] = True
                save_config(updated)
                ui.notify("Config saved. Restarting poller...", type="info")
                await poller.start()
                ui.notify("Poller restarted with new settings", type="positive")

            with ui.row().classes("gap-3"):
                ui.button("Test Connection", on_click=test_conn, icon="network_check").props("outline color=primary no-caps")
                ui.button("Save Config", on_click=save_and_apply, icon="save").props("color=primary no-caps")

            with ui.element("div").classes("sigen-card p-5 w-full flex flex-col gap-2"):
                with ui.row().classes("items-center justify-between"):
                    ui.label("Modbus Register Map (read-only, extendable in code)").classes("font-semibold text-slate-100")
                    ui.label(f"{len(REGISTERS)} registers").classes("text-xs text-slate-400")
                escaped_json = html.escape(json.dumps(REGISTERS, indent=2))
                with ui.element("pre").classes("text-xs bg-slate-950/80 border border-slate-800 p-3.5 rounded-xl overflow-auto text-slate-300"):
                    ui.html(f"<code>{escaped_json}</code>")
                ui.label("Tip: Edit REGISTERS dict in sigenstor/config.py to add more values (PV strings, temps, etc).").classes("text-xs text-slate-400")


def build_ui() -> None:
    """Build top-level NiceGUI script-mode UI and root timers."""
    ui.colors(
        primary="#0ea5e9",
        secondary="#10b981",
        accent="#38bdf8",
        dark="#0b1120",
        positive="#10b981",
        negative="#ef4444",
        info="#38bdf8",
        warning="#f59e0b",
    )
    ui.add_head_html(GLOBAL_CSS)

    build_sidebar()
    state.main_content = ui.column().classes("w-full")

    drawer_toggle_js = f"() => {{ const d = getElement({state.sidebar_drawer.id}); if (d) d.toggle(); }}"
    with ui.header().classes("sigen-header text-slate-100 items-center px-3 py-2"):
        btn_menu = (
            ui.button(icon="menu")
            .props('flat round dense color=white aria-label="Open menu"')
            .classes("menu-toggle q-mr-sm")
        )
        btn_menu.on("click", js_handler=drawer_toggle_js)
        ui.label(APP_TITLE).classes("text-sm sm:text-base font-semibold tracking-tight text-slate-100")

    show_dashboard()

    ui.timer(3.0, update_live_dashboard)
    ui.timer(0.6, update_live_dashboard, once=True)
    ui.timer(2.0, charts_auto_tick)
    state.last_chart_refresh_time = time.monotonic()
    ui.timer(0.1, _run_deferred_inits)
