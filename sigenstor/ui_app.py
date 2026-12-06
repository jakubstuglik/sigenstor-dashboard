"""NiceGUI UI layout, per-client session controller, views, and live update handlers."""
import asyncio
import calendar
import csv
import html
import json
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from nicegui import ui

from .analytics import (
    _parse_stored_ts,
    compute_battery_eta,
    compute_period_boundaries,
    compute_savings_and_co2,
    compute_self_sufficiency_pct,
    compute_window_stats,
    get_local_now,
    get_local_tz,
    resolve_eta_targets,
    smooth_rows,
    smoothing_button_props,
    to_local,
)
from .charts import (
    create_cost_chart,
    create_daily_history_chart,
    create_maintenance_chart,
    create_monthly_overview_chart,
    create_period_energy_chart,
    create_power_chart,
    create_sankey_figure,
    create_soc_chart,
    create_split_period_energy_charts,
    format_kw,
    make_mix_donut,
    make_soc_gauge,
    render_energy_flow_svg,
    render_hardware_diagnostics_html,
    status_badge,
)
from .config import (
    APP_TITLE,
    REGISTERS,
    get_battery_capacity_kwh,
    get_current_prices_pln,
    get_eta_reserve_setting,
    get_opusty_initial_bank_kwh,
    load_config,
    logger,
    save_config,
)
from .db import (
    aggregate_old_data,
    get_aggregation_runs,
    get_available_months,
    get_composite_readings,
    get_composite_readings_range,
    get_daily_history,
    get_daily_range,
    get_hourly_energy_buckets,
    get_hourly_energy_range,
    get_latest_reading,
    get_monthly_overview,
    get_multi_period_summaries,
    get_recent_raw,
    get_today_live_insights,
    invalidate_today_cache,
)
from .modbus_client import SigenModbusClient
from .models import Reading
from .poller import poller
from .tariffs import (
    BILLING_MODES,
    TAURON_TARIFFS,
    compare_tauron_tariffs_from_hourly,
    compute_hourly_tou_financials,
    compute_opusty_bank_before_month,
    compute_tou_financials,
    get_active_billing_mode,
    get_active_tariff_id,
    get_current_tariff_status,
    get_net_metering_ratio,
    get_rcem_sell_price_pln,
)

SUMMARY_LABEL_MAP = {
    "Today": "Today",
    "Yesterday": "Yesterday",
    "Week (rolling)": "This Week",
    "Month": "This Month",
    "Year": "This Year",
}

ZONE_SHORT_NAMES = {
    "off_peak": "Off-peak",
    "mid_peak": "Morning",
    "peak": "Peak",
    "flat": "Flat",
}

REFRESH_INTERVAL_OPTIONS = [2, 5, 10, 15, 25, 30, 60, 120]

PLOTLY_CONFIG = {
    "displaylogo": False,
    "responsive": True,
    "modeBarButtonsToRemove": ["lasso2d", "select2d", "autoScale2d"],
}


def _month_label(ym: str) -> str:
    try:
        y, m = int(ym[:4]), int(ym[5:7])
        return date(y, m, 1).strftime("%B %Y")
    except Exception:
        return ym


def _month_short_label(ym: str) -> str:
    try:
        y, m = int(ym[:4]), int(ym[5:7])
        return date(y, m, 1).strftime("%b %Y")
    except Exception:
        return ym


def _month_date_bounds(ym: str) -> Tuple[str, str]:
    y, m = int(ym[:4]), int(ym[5:7])
    last_day = calendar.monthrange(y, m)[1]
    return f"{y:04d}-{m:02d}-01", f"{y:04d}-{m:02d}-{last_day:02d}"


def _local_date_range_to_utc(start_date_iso: str, end_date_iso: str) -> Tuple[datetime, datetime]:
    sd = date.fromisoformat(start_date_iso.strip())
    ed = date.fromisoformat(end_date_iso.strip())
    if ed < sd:
        sd, ed = ed, sd
    tz = get_local_tz()
    s_loc = datetime(sd.year, sd.month, sd.day, 0, 0, 0, tzinfo=tz)
    e_loc = datetime(ed.year, ed.month, ed.day, 23, 59, 59, 999999, tzinfo=tz)
    return s_loc.astimezone(timezone.utc), e_loc.astimezone(timezone.utc)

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
.nicegui-plotly .modebar {
  opacity: 0.15;
  transition: opacity 0.2s ease;
}
.nicegui-plotly:hover .modebar {
  opacity: 0.95;
}
@keyframes sigenPulse {
  0%, 100% { opacity: 1; box-shadow: 0 0 0 0 rgba(52, 211, 153, 0.65); }
  50% { opacity: 0.65; box-shadow: 0 0 0 5px rgba(52, 211, 153, 0); }
}
.sigen-pulse {
  animation: sigenPulse 2.2s ease-in-out infinite;
}
@keyframes sigenFlowFwd {
  from { stroke-dashoffset: 24; }
  to { stroke-dashoffset: 0; }
}
@keyframes sigenFlowRev {
  from { stroke-dashoffset: 0; }
  to { stroke-dashoffset: 24; }
}
.sigen-flow-fwd {
  animation: sigenFlowFwd 1.4s linear infinite;
}
.sigen-flow-rev {
  animation: sigenFlowRev 1.4s linear infinite;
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


def _page_header(title: str, subtitle: str) -> None:
    with ui.column().classes("gap-0.5"):
        ui.label(title).classes("text-2xl sm:text-3xl font-bold tracking-tight text-slate-50")
        ui.label(subtitle).classes("text-xs sm:text-sm text-slate-400")


def _plotly(fig) -> Any:
    """Create a styled NiceGUI plotly element with clean modebar config."""
    el = ui.plotly(fig).classes("w-full")
    try:
        el._props["options"]["config"] = PLOTLY_CONFIG
    except Exception:
        pass
    return el


class DashboardSession:
    """Per-client UI session controller.
    Each call to `build_ui()` instantiates its own `DashboardSession` so multiple tabs,
    reloads, and desktop + mobile browsers never overwrite each other's `main_content`
    or leave sidebar buttons pointing at a deleted NiceGUI client.
    """

    def __init__(self) -> None:
        self.main_content: Any = None
        self.sidebar_drawer: Any = None
        self.nav_buttons: Dict[str, Any] = {}
        self.active_nav: str = "dashboard"
        self.view_seq: int = 0

        # Dashboard refs
        self.on_dashboard: bool = False
        self.live_cards: Dict[str, Any] = {}
        self.live_sublabels: Dict[str, Any] = {}
        self.live_last_update: Any = None
        self.live_badge_dot: Any = None
        self.live_badge_text: Any = None
        self.live_flow_svg: Any = None
        self.live_sankey: Any = None
        self.live_gauge: Any = None
        self.live_mix: Any = None
        self.live_bat_max_disch: Any = None
        self.live_bat_max_ch: Any = None
        self.live_inverter_meta: Any = None
        self.live_eta_prefix: Any = None
        self.live_eta_target_btn: Any = None
        self.live_eta_clock: Any = None
        self.live_eta_auto_item: Any = None
        self.live_eta_menu: Any = None
        self._last_eta_sig: Optional[Tuple[Any, ...]] = None
        self.live_hw_diag: Any = None
        self._last_diag_mono: float = 0.0
        self.today_insights: Dict[str, Any] = {}
        self.today_self_bar: Any = None
        self.period_charts: Tuple[Any, Any, Any] = (None, None, None)
        self.recent_flow_values: Deque[Tuple[float, float, float, float]] = deque(maxlen=3)
        self.last_rendered_ts: Optional[str] = None
        self.last_period_refresh: float = 0.0

        # Charts refs
        self.on_charts: bool = False
        self.current_range_key: Any = 1
        self.smoothing: int = 0
        self.power_visible: Dict[str, bool] = {"PV": True, "Battery": True, "Grid": True, "Load": True}
        self.charts_auto_refresh_enabled: bool = True
        self.chart_refresh_interval: int = 10
        self.last_chart_refresh_time: float = 0.0
        self.auto_status: Any = None
        self.plots: Dict[str, Any] = {"power": None, "soc": None, "cost": None}
        self.last_chart_rows: List[Dict[str, Any]] = []
        self.active_charts_loader: Optional[Callable[..., Any]] = None
        self.active_smoothing_updater: Optional[Callable[[int], None]] = None
        self._charts_loading: bool = False
        self._pending_chart_range: Any = None
        self._user_auto_refresh_pref: bool = True

        # Deferred init flags
        self.dashboard_period_defer: bool = False
        self.smoothing_defer: bool = False
        self.summary_defer: bool = False
        self.pending_summary_load: Optional[Callable[..., Any]] = None

        # Maintenance in-flight guard
        self.maintenance_running: bool = False

    def _is_alive(self) -> bool:
        try:
            if self.main_content is None:
                return False
            c = self.main_content.client
            return c is not None and not getattr(c, "_deleted", False)
        except Exception:
            return False

    def _set_active_nav(self, name: str) -> None:
        self.active_nav = name
        for key, btn in list(self.nav_buttons.items()):
            try:
                if key == name:
                    btn.classes(add="sigen-nav-active", remove="sigen-nav-idle")
                else:
                    btn.classes(add="sigen-nav-idle", remove="sigen-nav-active")
            except Exception:
                pass

    def _reset_page(self, nav_name: str, *, is_dashboard: bool = False, is_charts: bool = False) -> int:
        self.view_seq += 1
        self.on_dashboard = is_dashboard
        self.on_charts = is_charts
        if not is_dashboard:
            self.period_charts = (None, None, None)
            self.last_rendered_ts = None
            self.live_flow_svg = None
            self.live_eta_prefix = None
            self.live_eta_target_btn = None
            self.live_eta_clock = None
            self.live_eta_auto_item = None
            self.live_eta_menu = None
            self._last_eta_sig = None
            self.live_hw_diag = None
            self._last_diag_mono = 0.0
            self.today_insights.clear()
            self.today_self_bar = None
        if not is_charts:
            self.active_charts_loader = None
            self.active_smoothing_updater = None
            self.auto_status = None
            self._charts_loading = False
        self._set_active_nav(nav_name)
        self.main_content.clear()
        return self.view_seq

    async def refresh_period_energy_chart(self) -> None:
        seq = self.view_seq
        try:
            if not self.on_dashboard or not self._is_alive():
                return
            pdata, today_stats = await asyncio.gather(
                get_multi_period_summaries(),
                get_today_live_insights(),
            )
            if not self.on_dashboard or self.view_seq != seq or not self._is_alive():
                return

            figs = create_split_period_energy_charts(pdata)
            for ch, fig in zip(self.period_charts, figs):
                if ch is not None:
                    try:
                        ch.update_figure(fig)
                    except Exception:
                        pass

            try:
                buy_pln, sell_pln = get_current_prices_pln()
                fin_basic = compute_savings_and_co2(today_stats, buy_pln, sell_pln)
                tou = today_stats.get("tou_financials") or fin_basic
                self_pct = float(today_stats.get("self_sufficiency_pct", 0.0))

                if "self_pct" in self.today_insights:
                    self.today_insights["self_pct"].set_text(f"{self_pct:.1f}%")
                if self.today_self_bar is not None:
                    self.today_self_bar.style(f"width: {max(0.0, min(100.0, self_pct)):.1f}%;")
                if "pv" in self.today_insights:
                    self.today_insights["pv"].set_text(f"{today_stats.get('pv', 0.0):.2f} kWh")
                if "load" in self.today_insights:
                    self.today_insights["load"].set_text(f"{today_stats.get('load', 0.0):.2f} kWh")
                if "peaks" in self.today_insights:
                    self.today_insights["peaks"].set_text(
                        f"PV {today_stats.get('peak_pv_kw', 0.0):.2f} · Load {today_stats.get('peak_load_kw', 0.0):.2f} kW"
                    )
                if "net_bill" in self.today_insights:
                    self.today_insights["net_bill"].set_text(f"{tou['net_bill_pln']:+.2f} PLN")
                if "savings" in self.today_insights:
                    self.today_insights["savings"].set_text(f"{tou['savings_pln']:.2f} PLN")
                if "co2" in self.today_insights:
                    self.today_insights["co2"].set_text(f"{fin_basic['co2_avoided_kg']:.1f} kg")

                t_info = get_current_tariff_status()
                if "tariff_zone" in self.today_insights:
                    self.today_insights["tariff_zone"].set_text(
                        f"{t_info['tariff_short']} · {t_info['zone_label']} ({t_info['buy_pln']:.2f} PLN/kWh)"
                    )
                if "tariff_next" in self.today_insights:
                    self.today_insights["tariff_next"].set_text(
                        f"{t_info['next_change']} · {t_info['export_caption']}"
                    )
            except Exception:
                pass
        except Exception:
            pass

    async def charts_auto_tick(self) -> None:
        if not self.on_charts or self.active_charts_loader is None or self._charts_loading or not self._is_alive():
            return
        if isinstance(self.current_range_key, tuple):
            return
        seq = self.view_seq
        now = time.monotonic()
        if self.charts_auto_refresh_enabled and (now - self.last_chart_refresh_time >= self.chart_refresh_interval):
            self.last_chart_refresh_time = now
            self._charts_loading = True
            try:
                await self.active_charts_loader(self.current_range_key, from_auto=True)
                if self.on_charts and self.view_seq == seq and self.auto_status and self.charts_auto_refresh_enabled and self._is_alive():
                    self.auto_status.set_text(
                        f"Auto-refreshing every {self.chart_refresh_interval}s • updated {get_local_now().strftime('%H:%M:%S')}"
                    )
            except Exception:
                pass
            finally:
                self._charts_loading = False

    def _run_deferred_inits(self) -> None:
        if not self._is_alive():
            return
        if self.dashboard_period_defer:
            self.dashboard_period_defer = False
            if self.on_dashboard:
                try:
                    asyncio.create_task(self.refresh_period_energy_chart())
                except Exception:
                    pass
        if self.smoothing_defer:
            self.smoothing_defer = False
            if self.on_charts and self.active_smoothing_updater is not None:
                try:
                    self.active_smoothing_updater(self.smoothing)
                except Exception:
                    pass
        if self.summary_defer:
            self.summary_defer = False
            load_fn = self.pending_summary_load
            self.pending_summary_load = None
            if load_fn:
                try:
                    asyncio.create_task(load_fn())
                except Exception:
                    pass

    def build_sidebar(self) -> None:
        self.nav_buttons = {}
        drawer = (
            ui.left_drawer(top_corner=True, bottom_corner=True, value=False)
            .props(':breakpoint=1024 show-if-above :width=244')
            .classes("sigen-drawer")
        )
        drawer._props.pop("model-value", None)
        for lid, listener in list(drawer._event_listeners.items()):
            if getattr(listener, "type", "") in ("update:modelValue", "update:model-value"):
                drawer._event_listeners.pop(lid, None)

        self.sidebar_drawer = drawer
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

                    def make_nav_click(target_name: str):
                        async def _on_nav() -> None:
                            try:
                                if not self._is_alive():
                                    return
                                if target_name == "dashboard":
                                    self.show_dashboard()
                                elif target_name == "charts":
                                    await self.show_charts()
                                elif target_name == "summary":
                                    await self.show_summary()
                                elif target_name == "raw":
                                    await self.show_raw_data()
                                elif target_name == "maintenance":
                                    await self.show_maintenance()
                                elif target_name == "settings":
                                    self.show_settings()
                            except Exception as nav_err:
                                logger.warning(f"Navigation to {target_name} failed: {nav_err}")
                        return _on_nav

                    close_mobile_js = (
                        f"() => {{ if (window.innerWidth < 1024) {{ "
                        f"const d = getElement({drawer_id}); if (d) d.hide(); }} }}"
                    )

                    for label, func_name, icon in nav_items:
                        initial_cls = "sigen-nav-active" if func_name == self.active_nav else "sigen-nav-idle"
                        btn = (
                            ui.button(label, icon=icon, on_click=make_nav_click(func_name))
                            .props(f'flat no-caps align=left data-nav="{func_name}"')
                            .classes(f"w-full sigen-nav-btn {initial_cls}")
                        )
                        btn.on("click", js_handler=close_mobile_js)
                        self.nav_buttons[func_name] = btn

                with ui.column().classes("w-full px-2.5 pt-3 border-t border-slate-800/80 gap-0.5"):
                    with ui.row().classes("items-center gap-1.5"):
                        ui.element("span").classes("w-2 h-2 rounded-full bg-emerald-400")
                        ui.label("Modbus TCP · Read-Only").classes("text-[11px] text-slate-400")

    def update_live_dashboard(self) -> None:
        if not self.on_dashboard or not self._is_alive():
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
            age_sec = 0.0
            needs_refresh = r is None
            if r is not None:
                try:
                    age_sec = max(0.0, (datetime.now(timezone.utc) - _parse_stored_ts(r.timestamp)).total_seconds())
                    if age_sec > 8:
                        needs_refresh = True
                except Exception:
                    needs_refresh = True
            if needs_refresh:
                asyncio.create_task(ensure_latest())

            if r is None:
                return

            try:
                is_stale = age_sec > 30
                if self.live_badge_dot is not None:
                    if is_stale:
                        self.live_badge_dot.classes(add="bg-amber-400", remove="bg-emerald-400 sigen-pulse")
                    else:
                        self.live_badge_dot.classes(add="bg-emerald-400 sigen-pulse", remove="bg-amber-400")
                if self.live_badge_text is not None:
                    self.live_badge_text.set_text("STALE" if is_stale else "LIVE")
                    if is_stale:
                        self.live_badge_text.classes(add="text-amber-400", remove="text-emerald-400")
                    else:
                        self.live_badge_text.classes(add="text-emerald-400", remove="text-amber-400")
            except Exception:
                pass

            eta_setting = get_eta_reserve_setting()
            diag_mono = float(poller.diagnostics.get("updated_mono", 0.0)) if poller.diagnostics else 0.0
            eta_sig = (
                eta_setting,
                poller.ess_limits.get("backup_soc"),
                poller.ess_limits.get("discharge_cutoff_soc"),
                poller.ess_limits.get("charge_cutoff_soc"),
                diag_mono,
            )
            if self.last_rendered_ts == r.timestamp and self._last_eta_sig == eta_sig:
                now = time.monotonic()
                if now - self.last_period_refresh >= 60:
                    self.last_period_refresh = now
                    asyncio.create_task(self.refresh_period_energy_chart())
                return

            is_new_reading = self.last_rendered_ts != r.timestamp
            self.last_rendered_ts = r.timestamp
            self._last_eta_sig = eta_sig
            if is_new_reading:
                self.recent_flow_values.append((
                    float(r.pv_power or 0.0),
                    float(r.battery_power or 0.0),
                    float(r.grid_power or 0.0),
                    float(r.load_power or 0.0),
                ))
        except Exception:
            return

        cap = get_battery_capacity_kwh()
        eta_cfg = resolve_eta_targets(r.grid_status, poller.ess_limits, eta_setting)
        eta = compute_battery_eta(
            r.soc,
            r.battery_power,
            cap,
            reserve_soc=eta_cfg["reserve_soc"],
            target_charge_soc=eta_cfg["charge_target_soc"],
        )

        try:
            if "soc" in self.live_cards:
                self.live_cards["soc"].set_text(f"{r.soc:.1f}%" if r.soc is not None else "—")
            if "soc" in self.live_sublabels:
                self.live_sublabels["soc"].set_text(
                    f"{r.soc * cap / 100.0:.1f} / {cap:.0f} kWh" if r.soc is not None else "State of charge"
                )

            if "pv" in self.live_cards:
                self.live_cards["pv"].set_text(format_kw(r.pv_power))
            if "pv" in self.live_sublabels:
                self.live_sublabels["pv"].set_text("Generating" if (r.pv_power or 0.0) > 0.02 else "Standby")

            bp = r.battery_power or 0.0
            if "battery" in self.live_cards:
                arrow = "↑" if bp > 0.05 else ("↓" if bp < -0.05 else "→")
                bstr = "0.00" if abs(bp) < 0.005 else f"{bp:.2f}"
                self.live_cards["battery"].set_text(f"{bstr} kW {arrow}")
            if "battery" in self.live_sublabels:
                self.live_sublabels["battery"].set_text(eta["label"])

            gp = r.grid_power or 0.0
            if "grid" in self.live_cards:
                arrow = "↓" if gp > 0.05 else ("↑" if gp < -0.05 else "→")
                gstr = "0.00" if abs(gp) < 0.005 else f"{gp:.2f}"
                self.live_cards["grid"].set_text(f"{gstr} kW {arrow}")
            if "grid" in self.live_sublabels:
                self.live_sublabels["grid"].set_text(
                    "Importing" if gp > 0.05 else ("Exporting" if gp < -0.05 else "Balanced")
                )

            if "load" in self.live_cards:
                self.live_cards["load"].set_text(format_kw(r.load_power))
            if "load" in self.live_sublabels:
                self.live_sublabels["load"].set_text("Current demand")

            if "status" in self.live_cards:
                self.live_cards["status"].set_text(status_badge(r.grid_status))
            if "status" in self.live_sublabels:
                self.live_sublabels["status"].set_text("Grid tie healthy" if r.grid_status == 0 else "Check grid state")

            if self.live_last_update:
                self.live_last_update.set_text(
                    f"Last update: {to_local(_parse_stored_ts(r.timestamp)).strftime('%H:%M:%S')}"
                )

            if self.live_inverter_meta is not None:
                parts = []
                diag_now = poller.diagnostics or {}
                pcs_t = diag_now.get("pcs_temp_c")
                if pcs_t is not None and -15.0 <= pcs_t <= 110.0:
                    parts.append(f"Inv {pcs_t:.1f} °C")
                elif r.inverter_temp is not None and -15.0 <= r.inverter_temp <= 110.0:
                    parts.append(f"Inv {r.inverter_temp:.1f} °C")
                if diag_now.get("battery_soh") is not None:
                    parts.append(f"SOH {diag_now['battery_soh']:.0f}%")
                parts.append(f"ETA: {eta['label']} ({eta['clock']})")
                if eta_cfg.get("backup_soc") is not None:
                    parts.append(f"Backup {eta_cfg['backup_soc']:.0f}%")
                self.live_inverter_meta.set_text(" · ".join(parts))

            if self.live_hw_diag is not None:
                diag_now = poller.diagnostics or {}
                dm = float(diag_now.get("updated_mono", 0.0)) if diag_now else 0.0
                if dm != self._last_diag_mono or (not diag_now and self._last_diag_mono == 0.0):
                    self._last_diag_mono = dm
                    self.live_hw_diag.set_content(render_hardware_diagnostics_html(diag_now, cap))

            if self.live_eta_prefix is not None:
                if eta["mode"] == "charging":
                    self.live_eta_prefix.set_text("Floor")
                else:
                    self.live_eta_prefix.set_text(eta["prefix"])
            if self.live_eta_target_btn is not None:
                self.live_eta_target_btn.set_text(f"{eta_cfg['reserve_soc']:.0f}% ▾")
            if self.live_eta_clock is not None:
                if eta["mode"] == "charging":
                    self.live_eta_clock.set_text(f"{eta['label']} ({eta['clock']})")
                else:
                    self.live_eta_clock.set_text(eta["clock"])
            if self.live_eta_auto_item is not None:
                auto_s = eta_cfg.get("auto_soc")
                self.live_eta_auto_item.set_text(f"Auto ({auto_s:.0f}%)" if auto_s is not None else "Auto")
        except Exception:
            pass

        try:
            n = len(self.recent_flow_values)
            if n:
                avg_pv = sum(v[0] for v in self.recent_flow_values) / n
                avg_bat = sum(v[1] for v in self.recent_flow_values) / n
                avg_grd = sum(v[2] for v in self.recent_flow_values) / n
                avg_lod = sum(v[3] for v in self.recent_flow_values) / n
            else:
                avg_pv, avg_bat, avg_grd, avg_lod = r.pv_power or 0, r.battery_power or 0, r.grid_power or 0, r.load_power or 0

            if self.live_flow_svg is not None:
                self.live_flow_svg.set_content(
                    render_energy_flow_svg(
                        r.soc, r.pv_power, r.battery_power, r.grid_power, r.load_power, r.grid_status, cap,
                        reserve_soc=eta_cfg["reserve_soc"],
                        target_charge_soc=eta_cfg["charge_target_soc"],
                        show_eta_text=False,
                    )
                )
            if self.live_sankey is not None:
                self.live_sankey.update_figure(create_sankey_figure(avg_pv, avg_bat, avg_grd, avg_lod))
        except Exception:
            pass

        try:
            if self.live_gauge is not None:
                self.live_gauge.update_figure(make_soc_gauge(r.soc or 0.0))
            if self.live_mix is not None:
                self.live_mix.update_figure(make_mix_donut(r.pv_power, r.battery_power, r.grid_power, r.load_power))
            if self.live_bat_max_disch is not None:
                md = r.battery_max_discharge_power
                self.live_bat_max_disch.set_text(f"{md:.2f}" if md is not None else "—")
            if self.live_bat_max_ch is not None:
                mc = r.battery_max_charge_power
                self.live_bat_max_ch.set_text(f"{mc:.2f}" if mc is not None else "—")
        except Exception:
            pass

        try:
            now = time.monotonic()
            if now - self.last_period_refresh >= 60:
                self.last_period_refresh = now
                asyncio.create_task(self.refresh_period_energy_chart())
        except Exception:
            pass

    def show_dashboard(self) -> None:
        self._reset_page("dashboard", is_dashboard=True)
        self.live_cards.clear()
        self.live_sublabels.clear()
        self.today_insights.clear()
        self.last_rendered_ts = None

        cap_kwh = get_battery_capacity_kwh()

        with self.main_content:
            with ui.column().classes("w-full max-w-[1600px] mx-auto px-4 sm:px-6 py-5 gap-5"):
                with ui.row().classes("w-full items-center justify-between flex-wrap gap-3 order-1"):
                    _page_header("Real-time Dashboard", "Live inverter telemetry, power flow & daily insights")
                    with ui.row().classes(
                        "items-center gap-2.5 px-3 py-1.5 rounded-full "
                        "bg-slate-900/80 border border-slate-700/70"
                    ):
                        self.live_badge_dot = ui.element("span").classes("w-2 h-2 rounded-full bg-emerald-400 sigen-pulse")
                        self.live_badge_text = ui.label("LIVE").classes("text-[11px] font-bold tracking-wider text-emerald-400")
                        ui.element("span").classes("w-px h-3.5 bg-slate-700")
                        self.live_last_update = ui.label("Last update: —").classes("text-xs text-slate-300 value-num")

                # Mobile-first ordering: Live Power Flow SVG appears before KPI cards on mobile (<1024px)
                with ui.element("div").classes("grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-6 gap-3 w-full order-3 lg:order-2"):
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
                                sub_label = ui.label(sub_default).classes("text-[11px] text-slate-400 leading-tight truncate")
                            self.live_cards[key] = val_label
                            self.live_sublabels[key] = sub_label

                    make_card("Battery SOC", "battery_charging_full", "soc", "#06b6d4", "bg-cyan-500/15", "text-cyan-400", "State of charge")
                    make_card("PV Power", "wb_sunny", "pv", "#f59e0b", "bg-amber-500/15", "text-amber-400", "Solar generation")
                    make_card("Battery", "battery_std", "battery", "#10b981", "bg-emerald-500/15", "text-emerald-400", "Standby")
                    make_card("Grid", "electrical_services", "grid", "#3b82f6", "bg-blue-500/15", "text-blue-400", "Balanced")
                    make_card("House Load", "home", "load", "#f97316", "bg-orange-500/15", "text-orange-400", "Current demand")
                    make_card("System Status", "power", "status", "#94a3b8", "bg-slate-500/15", "text-slate-300", "Grid tie")

                # HERO ROW: Animated Live Power Flow Diagram + Today at a Glance (first on mobile!)
                with ui.element("div").classes("grid grid-cols-1 lg:grid-cols-12 gap-4 w-full order-2 lg:order-3"):
                    with ui.element("div").classes("sigen-card p-4 lg:col-span-7 flex flex-col justify-between gap-2"):
                        with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("hub").classes("text-lg text-sky-400")
                                ui.label("Live Power Flow").classes("text-base sm:text-lg font-semibold text-slate-100 section-title")
                            self.live_inverter_meta = ui.label("Waiting for telemetry…").classes("text-[11px] text-slate-400 value-num")
                        init_eta_cfg = resolve_eta_targets(None, poller.ess_limits, get_eta_reserve_setting())
                        with ui.element("div").classes("relative w-full max-w-[640px] mx-auto"):
                            self.live_flow_svg = ui.html(
                                render_energy_flow_svg(
                                    0, 0, 0, 0, 0, None, cap_kwh,
                                    reserve_soc=init_eta_cfg["reserve_soc"],
                                    target_charge_soc=init_eta_cfg["charge_target_soc"],
                                    show_eta_text=False,
                                )
                            ).classes("w-full")

                            # Interactive ETA caption positioned directly below the Battery circle
                            with ui.column().classes("items-center gap-0").style(
                                "position:absolute; left:82.85%; top:68.5%; transform:translateX(-50%); max-width:44%; z-index:5;"
                            ):
                                with ui.row().classes("items-center justify-center gap-1 flex-nowrap"):
                                    self.live_eta_prefix = ui.label("Floor").classes(
                                        "text-[11px] sm:text-xs font-semibold text-slate-200 whitespace-nowrap value-num leading-none"
                                    )
                                    self.live_eta_target_btn = ui.button(
                                        f"{init_eta_cfg['reserve_soc']:.0f}% ▾"
                                    ).props("flat dense no-caps size=xs data-eta-reserve-btn").classes(
                                        "px-1.5 py-0 min-h-0 h-5 rounded-md bg-slate-800/95 border border-sky-500/45 "
                                        "text-sky-300 hover:bg-sky-500/20 text-[11px] font-bold value-num leading-none"
                                    )

                                    def _pick_eta_reserve(val: Any) -> None:
                                        c = load_config()
                                        c["eta_reserve_soc"] = val
                                        save_config(c)
                                        if self.live_eta_menu is not None:
                                            try:
                                                self.live_eta_menu.close()
                                            except Exception:
                                                pass
                                        self._last_eta_sig = None
                                        self.update_live_dashboard()
                                        if val == "auto":
                                            res_now = resolve_eta_targets(
                                                poller.latest_reading.grid_status if poller.latest_reading else None,
                                                poller.ess_limits,
                                                "auto",
                                            )
                                            ui.notify(f"ETA reserve: {res_now['source_label']}", type="positive")
                                        else:
                                            ui.notify(f"ETA reserve floor set to {float(val):.0f}%", type="positive")

                                    with self.live_eta_target_btn:
                                        with ui.menu().props('dark anchor="bottom middle" self="top middle" :offset="[0, 8]"').style(
                                            "background:#0f172a; border:1px solid rgba(56,189,248,0.45); "
                                            "border-radius:12px; padding:5px 7px; box-shadow:0 12px 32px rgba(0,0,0,0.65);"
                                        ) as eta_menu:
                                            self.live_eta_menu = eta_menu
                                            with ui.row().classes("items-center gap-1 flex-nowrap"):
                                                auto_lbl = (
                                                    f"Auto ({init_eta_cfg['auto_soc']:.0f}%)"
                                                    if init_eta_cfg.get("auto_soc") is not None
                                                    else "Auto"
                                                )
                                                self.live_eta_auto_item = ui.button(
                                                    auto_lbl,
                                                    on_click=lambda: _pick_eta_reserve("auto"),
                                                ).props("dense no-caps size=xs color=primary outline data-eta-opt=auto").classes("px-2 text-[11px] whitespace-nowrap")
                                                for pct_opt in (5, 10, 15, 20, 30, 40, 50):
                                                    ui.button(
                                                        f"{pct_opt}%",
                                                        on_click=(lambda v=pct_opt: _pick_eta_reserve(v)),
                                                    ).props(f"dense flat no-caps size=xs text-color=white data-eta-opt={pct_opt}").classes(
                                                        "px-1.5 text-[11px] hover:bg-slate-800 rounded whitespace-nowrap value-num"
                                                    )

                                self.live_eta_clock = ui.label("—").classes(
                                    "text-[10px] text-slate-400 text-center whitespace-nowrap value-num leading-tight mt-0.5"
                                )

                    with ui.element("div").classes("sigen-card p-4 lg:col-span-5 flex flex-col justify-between gap-3.5"):
                        with ui.row().classes("w-full items-center justify-between"):
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("insights").classes("text-lg text-emerald-400")
                                ui.label("Today at a Glance").classes("text-base sm:text-lg font-semibold text-slate-100 section-title")
                            ui.label("Live daily totals").classes(
                                "text-[11px] px-2 py-0.5 rounded-full bg-slate-800/90 text-slate-400 border border-slate-700/60"
                            )

                        with ui.column().classes("w-full gap-1.5"):
                            with ui.row().classes("w-full items-baseline justify-between"):
                                ui.label("Self-Sufficiency Today").classes("text-xs font-medium text-slate-400")
                                self.today_insights["self_pct"] = ui.label("—").classes("text-lg font-bold text-emerald-400 value-num")
                            with ui.element("div").classes("w-full h-2.5 rounded-full bg-slate-800/90 overflow-hidden"):
                                self.today_self_bar = ui.element("div").classes(
                                    "h-full rounded-full bg-gradient-to-r from-emerald-500 to-cyan-400 transition-all duration-500"
                                ).style("width: 0%;")

                        with ui.element("div").classes("grid grid-cols-2 gap-2.5 w-full"):
                            def _mini_stat(label: str, key: str, accent: str) -> None:
                                with ui.element("div").classes("p-2.5 rounded-xl bg-slate-900/70 border border-slate-800/90 flex flex-col gap-0.5"):
                                    ui.label(label).classes("text-[11px] text-slate-400")
                                    self.today_insights[key] = ui.label("—").classes(f"text-sm sm:text-base font-bold value-num {accent}")

                            _mini_stat("☀️ PV Yield Today", "pv", "text-amber-300")
                            _mini_stat("🏠 House Load Today", "load", "text-orange-300")
                            _mini_stat("💰 Saved vs Grid", "savings", "text-emerald-300")
                            _mini_stat("🧾 Est. Grid Bill", "net_bill", "text-sky-300")
                            _mini_stat("⚡ Peak Power", "peaks", "text-slate-200")
                            _mini_stat("🌿 CO₂ Avoided", "co2", "text-teal-300")

                        t_now = get_current_tariff_status()
                        with ui.element("div").classes(
                            "w-full min-w-0 overflow-hidden px-3 py-2 rounded-xl bg-slate-900/80 border border-slate-800/90 flex flex-col gap-0.5"
                        ):
                            with ui.row().classes("w-full items-center justify-between gap-2 flex-nowrap min-w-0"):
                                with ui.row().classes("items-center gap-1.5 min-w-0 flex-1 overflow-hidden"):
                                    ui.element("span").style(
                                        f"width:8px;height:8px;border-radius:9999px;background:{t_now['color']};flex:none;"
                                    )
                                    self.today_insights["tariff_zone"] = ui.label(
                                        f"{t_now['tariff_short']} · {t_now['zone_label']} ({t_now['buy_pln']:.2f} PLN/kWh)"
                                    ).classes("text-xs font-semibold text-slate-100 truncate value-num min-w-0")
                                ui.button("Tariff", on_click=self.show_settings).props("flat dense no-caps size=xs color=primary").classes("flex-none")
                            self.today_insights["tariff_next"] = ui.label(
                                f"{t_now['next_change']} · {t_now['export_caption']}"
                            ).classes("text-[10px] text-slate-400 leading-snug whitespace-normal break-words value-num")

                # Smoothed Energy Flow bars
                with ui.element("div").classes("sigen-card p-4 w-full order-4"):
                    with ui.row().classes("w-full items-center justify-between flex-wrap gap-2 mb-1"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("swap_horiz").classes("text-lg text-sky-400")
                            ui.label("Energy Flow").classes("text-base sm:text-lg font-semibold text-slate-100 section-title")
                            ui.label("Mean of last 3 readings").classes(
                                "text-[11px] px-2 py-0.5 rounded-full bg-slate-800/90 text-slate-400 border border-slate-700/60"
                            )
                        ui.label("+ charge / import · − discharge / export").classes("text-[11px] text-slate-500")
                    self.live_sankey = _plotly(create_sankey_figure(0, 0, 0, 0))

                # Battery Gauge + Load Supply Mix
                with ui.element("div").classes("grid grid-cols-1 lg:grid-cols-2 gap-4 w-full order-5"):
                    with ui.element("div").classes("sigen-card p-4 flex flex-col justify-between"):
                        with ui.row().classes("w-full items-center justify-between mb-1"):
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("battery_5_bar").classes("text-lg text-emerald-400")
                                ui.label("Battery State of Charge").classes("text-base font-semibold text-slate-100")
                            ui.label(f"{cap_kwh:.1f} kWh pack").classes(
                                "text-[11px] px-2 py-0.5 rounded-full bg-slate-800/90 text-slate-400 border border-slate-700/60"
                            )
                        self.live_gauge = _plotly(make_soc_gauge(0))
                        with ui.row().classes("w-full items-center justify-center gap-3 pt-2 border-t border-slate-800/80 flex-wrap"):
                            with ui.row().classes("items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-900/70 border border-slate-800"):
                                ui.label("Max disch").classes("text-[11px] text-slate-400")
                                self.live_bat_max_disch = ui.label("—").classes("font-mono text-slate-100 text-xs font-semibold value-num")
                                ui.label("kW").classes("text-[11px] text-slate-500")
                            with ui.row().classes("items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-900/70 border border-slate-800"):
                                ui.label("Max ch").classes("text-[11px] text-slate-400")
                                self.live_bat_max_ch = ui.label("—").classes("font-mono text-slate-100 text-xs font-semibold value-num")
                                ui.label("kW").classes("text-[11px] text-slate-500")

                    with ui.element("div").classes("sigen-card p-4 flex flex-col justify-between"):
                        with ui.row().classes("w-full items-center justify-between mb-1"):
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("donut_large").classes("text-lg text-amber-400")
                                ui.label("Load Supply Mix").classes("text-base font-semibold text-slate-100")
                            ui.label("Live share").classes(
                                "text-[11px] px-2 py-0.5 rounded-full bg-slate-800/90 text-slate-400 border border-slate-700/60"
                            )
                        self.live_mix = _plotly(make_mix_donut(0, 0, 0, 0))

                # Hardware Health, 3-Phase Grid Quality, PV MPPT Strings & Lifetime Inverter Meters
                with ui.element("div").classes("sigen-card p-4 w-full flex flex-col gap-3 order-6"):
                    with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("memory").classes("text-lg text-cyan-400")
                            ui.label("Hardware Diagnostics & 3-Phase Grid").classes("text-base sm:text-lg font-semibold text-slate-100 section-title")
                        ui.label("Live Modbus registers · Slave 247 + Inverter").classes(
                            "text-[11px] px-2 py-0.5 rounded-full bg-slate-800/90 text-slate-400 border border-slate-700/60"
                        )
                    self.live_hw_diag = ui.html(
                        render_hardware_diagnostics_html(poller.diagnostics, cap_kwh)
                    ).classes("w-full")

                # Energy by Period (3 independent-scale cards)
                with ui.column().classes("w-full gap-2.5 order-7"):
                    with ui.row().classes("w-full items-center justify-between"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("bar_chart").classes("text-lg text-sky-400")
                            ui.label("Energy by Period (kWh)").classes("text-base sm:text-lg font-semibold text-slate-100 section-title")
                        ui.label("Independent y-axis per group").classes("text-[11px] text-slate-500")

                    with ui.element("div").classes("grid grid-cols-1 md:grid-cols-3 gap-4 w-full"):
                        with ui.element("div").classes("sigen-card p-3.5"):
                            p1 = _plotly(create_period_energy_chart([], title="Today + Yesterday"))
                        with ui.element("div").classes("sigen-card p-3.5"):
                            p2 = _plotly(create_period_energy_chart([], title="Week + Month"))
                        with ui.element("div").classes("sigen-card p-3.5"):
                            p3 = _plotly(create_period_energy_chart([], title="Year"))
                        self.period_charts = (p1, p2, p3)

                self.dashboard_period_defer = True
                if poller.latest_reading:
                    try:
                        self.update_live_dashboard()
                    except Exception:
                        pass

                ui.label("Data is polled in background and saved to SQLite. Charts update automatically.").classes("text-xs text-slate-500 order-8")

    async def open_charts_range(self, start_date_iso: str, end_date_iso: str, label: str) -> None:
        """Jump straight from Summary (or elsewhere) to Historical Charts loaded for a specific date range."""
        self._pending_chart_range = ("custom", start_date_iso, end_date_iso, label)
        await self.show_charts()

    async def show_charts(self) -> None:
        seq = self._reset_page("charts", is_charts=True)

        cfg = load_config()
        initial_custom = self._pending_chart_range
        self._pending_chart_range = None
        self._user_auto_refresh_pref = bool(cfg.get("auto_refresh_enabled", True))

        if isinstance(initial_custom, tuple) and len(initial_custom) == 4 and initial_custom[0] == "custom":
            self.current_range_key = initial_custom
            self.charts_auto_refresh_enabled = False
        else:
            self.current_range_key = 1
            self.charts_auto_refresh_enabled = self._user_auto_refresh_pref

        self.power_visible = cfg.get("power_visible", {"PV": True, "Battery": True, "Grid": True, "Load": True}).copy()
        self.smoothing = int(cfg.get("smoothing", 0))
        interval = int(cfg.get("auto_refresh_interval", 10))
        self.chart_refresh_interval = interval if interval in REFRESH_INTERVAL_OPTIONS else 10
        self.plots = {"power": None, "soc": None, "cost": None}
        self.last_chart_rows = []
        t_status = get_current_tariff_status(cfg=cfg)
        avail_months = await get_available_months()
        if self.view_seq != seq or not self._is_alive():
            return

        ranges: List[Tuple[str, Any]] = [
            ("Last 1h", 1),
            ("Last 6h", 6),
            ("Last 24h", 24),
            ("Today", "today"),
            ("Yesterday", "yesterday"),
            ("Last 7 days", 24 * 7),
            ("Last 30 days", 24 * 30),
        ]
        period_buttons: Dict[Any, Any] = {}
        smoothing_buttons: Dict[int, Any] = {}
        kpi_refs: Dict[str, Any] = {}
        chart_container: Any = None
        pause_btn: Any = None
        high_res_raw = [False]
        suppress_month_change = [False]

        today_iso = get_local_now().date().isoformat()
        month_options: Dict[str, str] = {"": "Select past month…"}
        for ym in avail_months:
            month_options[ym] = _month_label(ym)

        init_from = today_iso
        init_to = today_iso
        init_month_val = ""
        if isinstance(self.current_range_key, tuple):
            _, init_from, init_to, _ = self.current_range_key
            ym_cand = init_from[:7]
            if ym_cand in month_options:
                ms, me = _month_date_bounds(ym_cand)
                if ms == init_from and me == init_to:
                    init_month_val = ym_cand

        with self.main_content:
            with ui.column().classes("w-full max-w-[1600px] mx-auto px-4 sm:px-6 py-5 gap-4"):
                with ui.row().classes("w-full items-center justify-between flex-wrap gap-3 order-1"):
                    _page_header(
                        "Historical Charts",
                        f"Power flows, battery SOC & ToU bill · {t_status['tariff_short']} · {t_status['billing_short']}",
                    )

                    def export_window_csv() -> None:
                        if not self.last_chart_rows:
                            ui.notify("No chart data in current window to export", type="warning")
                            return
                        output = StringIO()
                        fields = ["timestamp", "soc", "pv_power", "battery_power", "grid_power", "load_power", "grid_status"]
                        writer = csv.DictWriter(output, fieldnames=fields)
                        writer.writeheader()
                        for r in self.last_chart_rows:
                            writer.writerow({k: r.get(k) for k in fields})
                        if isinstance(self.current_range_key, tuple):
                            fname = f"sigenstor_charts_{self.current_range_key[1]}_to_{self.current_range_key[2]}.csv"
                        else:
                            fname = f"sigenstor_charts_{self.current_range_key}.csv"
                        ui.download(output.getvalue().encode("utf-8"), fname, "text/csv")
                        ui.notify("Window CSV exported", type="positive")

                    ui.button("Export Window CSV", on_click=export_window_csv, icon="download").props("outline color=primary size=sm no-caps")

                def update_active_button(active_key: Any) -> None:
                    for k, btn in period_buttons.items():
                        if k == active_key:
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

                def _sync_pause_btn() -> None:
                    if pause_btn is not None:
                        try:
                            pause_btn.set_text(
                                "▶ Resume Auto-Refresh" if not self.charts_auto_refresh_enabled else "⏸ Pause Auto-Refresh"
                            )
                        except Exception:
                            pass

                async def _fetch_rows_for_key(rkey: Any) -> Tuple[List[Dict[str, Any]], str]:
                    if isinstance(rkey, tuple) and len(rkey) == 4 and rkey[0] == "custom":
                        _, s_d, e_d, lbl = rkey
                        s_utc, e_utc = _local_date_range_to_utc(s_d, e_d)
                        span_h = (e_utc - s_utc).total_seconds() / 3600.0
                        rows = await get_composite_readings_range(s_utc, e_utc, high_res=high_res_raw[0])
                        res_tag = ""
                        if high_res_raw[0] and span_h <= 48.5:
                            res_tag = " · 2s raw"
                        elif span_h > 24 * 45:
                            res_tag = " · hourly avg"
                        return rows, f"Power ({lbl}{res_tag})"
                    if rkey == "today":
                        bounds = compute_period_boundaries()
                        _, s_utc, e_utc = bounds[0]
                        return await get_composite_readings_range(s_utc, e_utc), "Power (Today)"
                    if rkey == "yesterday":
                        bounds = compute_period_boundaries()
                        _, s_utc, e_utc = bounds[1]
                        return await get_composite_readings_range(s_utc, e_utc), "Power (Yesterday)"
                    hrs = int(rkey)
                    return await get_composite_readings(hrs), f"Power (last {hrs}h)"

                async def load_and_render(range_key: Any, from_auto: bool = False) -> None:
                    try:
                        raw_rows, chart_title = await _fetch_rows_for_key(range_key)
                        if not self.on_charts or self.view_seq != seq or not self._is_alive():
                            return

                        self.last_chart_rows = raw_rows
                        buy, sell = get_current_prices_pln()
                        wstats = compute_window_stats(raw_rows, buy, sell)
                        tou_win = compute_tou_financials(raw_rows, _parse_stored_ts)

                        if "pv" in kpi_refs:
                            kpi_refs["pv"].set_text(f"{wstats['pv_kwh']:.2f} kWh")
                        if "peak_pv" in kpi_refs:
                            kpi_refs["peak_pv"].set_text(f"{wstats['peak_pv_kw']:.2f} kW")
                        if "load" in kpi_refs:
                            kpi_refs["load"].set_text(f"{wstats['load_kwh']:.2f} kWh")
                        if "peak_load" in kpi_refs:
                            kpi_refs["peak_load"].set_text(f"{wstats['peak_load_kw']:.2f} kW")
                        if "self" in kpi_refs:
                            kpi_refs["self"].set_text(f"{wstats['self_sufficiency_pct']:.1f}%")
                        if "net" in kpi_refs:
                            net_val = float(tou_win.get("net_bill_pln", 0.0))
                            sav_val = float(tou_win.get("savings_pln", 0.0))
                            if net_val <= 0.005 and sav_val > 0.005:
                                if "net_label" in kpi_refs:
                                    kpi_refs["net_label"].set_text("Est. Savings (0 PLN bill)")
                                kpi_refs["net"].set_text(f"{sav_val:.2f} PLN")
                                kpi_refs["net"].classes(add="text-emerald-300", remove="text-sky-300")
                            else:
                                if "net_label" in kpi_refs:
                                    kpi_refs["net_label"].set_text("Est. Grid Bill")
                                kpi_refs["net"].set_text(f"{net_val:+.2f} PLN")
                                kpi_refs["net"].classes(add="text-sky-300", remove="text-emerald-300")

                        plot_rows = smooth_rows(raw_rows, self.smoothing) if self.smoothing > 1 else raw_rows
                        fig1 = create_power_chart(plot_rows, chart_title, visible=self.power_visible)
                        fig2 = create_soc_chart(plot_rows)
                        cfig = create_cost_chart(plot_rows, buy, sell)

                        if self.plots["power"] is None:
                            chart_container.clear()
                            with chart_container:
                                with ui.element("div").classes("sigen-card p-4 w-full"):
                                    self.plots["power"] = _plotly(fig1)
                                    if t_status["is_tou"]:
                                        ui.label("Shaded bands indicate Tauron Peak (rose) & Morning Peak (amber) hours on ≤48h ranges.").classes(
                                            "text-[11px] text-slate-500 mt-1"
                                        )
                                with ui.element("div").classes("sigen-card p-4 w-full"):
                                    self.plots["soc"] = _plotly(fig2)
                                if cfig:
                                    with ui.element("div").classes("sigen-card p-4 w-full"):
                                        self.plots["cost"] = _plotly(cfig)
                        else:
                            self.plots["power"].update_figure(fig1)
                            self.plots["soc"].update_figure(fig2)
                            if cfig and self.plots.get("cost"):
                                self.plots["cost"].update_figure(cfig)
                            elif cfig and not self.plots.get("cost"):
                                with chart_container:
                                    with ui.element("div").classes("sigen-card p-4 w-full"):
                                        self.plots["cost"] = _plotly(cfig)

                        if not from_auto and self.auto_status and self.view_seq == seq:
                            if isinstance(self.current_range_key, tuple):
                                _, sd, ed, lbl = self.current_range_key
                                pts_txt = f"{len(raw_rows):,} pts"
                                self.auto_status.set_text(
                                    f"Historical range: {lbl} ({sd} → {ed}, {pts_txt}) — auto-refresh paused"
                                )
                            elif self.charts_auto_refresh_enabled:
                                self.auto_status.set_text(
                                    f"Auto-refreshing every {self.chart_refresh_interval}s — preset period active"
                                )
                            else:
                                self.auto_status.set_text("Auto-refresh PAUSED — use Refresh or range buttons to update")
                        update_active_button(self.current_range_key)
                        update_smoothing_buttons(self.smoothing)
                    except Exception:
                        pass

                self.active_charts_loader = load_and_render
                self.active_smoothing_updater = update_smoothing_buttons

                # Controls card (3-tier layout: live presets, past period picker, series/smoothing)
                with ui.element("div").classes("sigen-card p-4 w-full flex flex-col gap-3"):
                    with ui.row().classes("w-full gap-2 items-center justify-between flex-wrap"):
                        with ui.row().classes("gap-1.5 items-center flex-wrap"):
                            for label, rkey in ranges:
                                def make_handler(k: Any = rkey):
                                    async def hnd():
                                        self.current_range_key = k
                                        self.charts_auto_refresh_enabled = self._user_auto_refresh_pref
                                        _sync_pause_btn()
                                        suppress_month_change[0] = True
                                        try:
                                            month_sel.value = ""
                                        finally:
                                            suppress_month_change[0] = False
                                        await load_and_render(k)
                                    return hnd
                                period_buttons[rkey] = ui.button(label, on_click=make_handler()).props("size=sm no-caps")

                        with ui.row().classes("gap-2 items-center flex-wrap"):
                            refresh_input = ui.select(
                                options=REFRESH_INTERVAL_OPTIONS,
                                value=self.chart_refresh_interval,
                                label="Auto-refresh (s)",
                            ).props("dense outlined dark").classes("w-36")

                            def apply_refresh_period() -> None:
                                try:
                                    val = max(2, int(refresh_input.value))
                                    self.chart_refresh_interval = val
                                    c = load_config()
                                    c["auto_refresh_interval"] = val
                                    save_config(c)
                                    if self.auto_status:
                                        self.auto_status.set_text(f"Auto-refreshing every {val}s — will take effect on next tick")
                                except Exception:
                                    pass

                            ui.button("Apply", on_click=apply_refresh_period).props("size=sm no-caps color=primary")

                            def toggle_auto_refresh() -> None:
                                self.charts_auto_refresh_enabled = not self.charts_auto_refresh_enabled
                                self._user_auto_refresh_pref = self.charts_auto_refresh_enabled
                                c = load_config()
                                c["auto_refresh_enabled"] = self.charts_auto_refresh_enabled
                                save_config(c)
                                _sync_pause_btn()
                                if self.auto_status:
                                    if self.charts_auto_refresh_enabled:
                                        self.last_chart_refresh_time = time.monotonic()
                                        self.auto_status.set_text(
                                            f"Auto-refreshing every {self.chart_refresh_interval}s — preset period active"
                                        )
                                    else:
                                        self.auto_status.set_text("Auto-refresh PAUSED — use Refresh or range buttons to update")

                            initial_pause_text = (
                                "▶ Resume Auto-Refresh" if not self.charts_auto_refresh_enabled else "⏸ Pause Auto-Refresh"
                            )
                            pause_btn = ui.button(initial_pause_text, on_click=toggle_auto_refresh).props("size=sm outline no-caps color=primary")

                            async def do_refresh() -> None:
                                await load_and_render(self.current_range_key)

                            ui.button("Refresh Charts", on_click=do_refresh, icon="refresh").props("size=sm no-caps color=primary")

                    ui.element("div").classes("w-full h-px bg-slate-800/80")

                    # Past Period & Custom Date Explorer row
                    with ui.row().classes("w-full gap-2.5 items-center flex-wrap"):
                        with ui.row().classes("items-center gap-1.5"):
                            ui.icon("history").classes("text-base text-sky-400")
                            ui.label("Explore Past:").classes("text-xs font-medium text-slate-300")

                        from_input = ui.input(label="From", value=init_from).props("dense outlined dark type=date").classes("w-40")
                        to_input = ui.input(label="To", value=init_to).props("dense outlined dark type=date").classes("w-40")

                        async def on_month_pick(e) -> None:
                            if suppress_month_change[0]:
                                return
                            ym = str(e.value or "")
                            if not ym:
                                return
                            s_d, e_d = _month_date_bounds(ym)
                            from_input.value = s_d
                            to_input.value = e_d
                            self.current_range_key = ("custom", s_d, e_d, _month_label(ym))
                            self.charts_auto_refresh_enabled = False
                            _sync_pause_btn()
                            await load_and_render(self.current_range_key)

                        month_sel = ui.select(
                            options=month_options,
                            value=init_month_val,
                            label="Month",
                            on_change=on_month_pick,
                        ).props("dense outlined dark data-charts-month-select").classes("w-48")

                        async def load_custom_dates() -> None:
                            s_raw = str(from_input.value or "").strip()
                            e_raw = str(to_input.value or "").strip()
                            try:
                                sd = date.fromisoformat(s_raw)
                                ed = date.fromisoformat(e_raw)
                                if ed < sd:
                                    sd, ed = ed, sd
                                    from_input.value = sd.isoformat()
                                    to_input.value = ed.isoformat()
                            except Exception:
                                ui.notify("Enter valid From / To dates (YYYY-MM-DD)", type="warning")
                                return
                            lbl = sd.isoformat() if sd == ed else f"{sd.isoformat()} → {ed.isoformat()}"
                            suppress_month_change[0] = True
                            try:
                                month_sel.value = ""
                            finally:
                                suppress_month_change[0] = False
                            self.current_range_key = ("custom", sd.isoformat(), ed.isoformat(), lbl)
                            self.charts_auto_refresh_enabled = False
                            _sync_pause_btn()
                            await load_and_render(self.current_range_key)

                        ui.button("Load Range", on_click=load_custom_dates, icon="search").props("size=sm no-caps color=primary")

                        async def on_high_res_toggle(e) -> None:
                            high_res_raw[0] = bool(e.value)
                            if isinstance(self.current_range_key, tuple):
                                _, sd, ed, _ = self.current_range_key
                                s_utc, e_utc = _local_date_range_to_utc(sd, ed)
                                if high_res_raw[0] and (e_utc - s_utc).total_seconds() > 48.5 * 3600:
                                    ui.notify("High-res 2s applies to custom ranges of 1–2 days (≤48h)", type="info")
                                    return
                                await load_and_render(self.current_range_key)

                        ui.switch("High-res 2s (≤48h)", value=False, on_change=on_high_res_toggle).props("dense size=sm").classes("ml-auto text-xs text-slate-300")

                    update_active_button(self.current_range_key)
                    ui.element("div").classes("w-full h-px bg-slate-800/80")

                    with ui.row().classes("w-full gap-2 items-center flex-wrap"):
                        ui.label("Power:").classes("text-xs font-medium text-slate-400 mr-1")
                        for name, color in [("PV", "#fbbf24"), ("Battery", "#34d399"), ("Grid", "#38bdf8"), ("Load", "#fb923c")]:
                            def make_toggle(n: str = name, c: str = color):
                                async def on_change(e):
                                    self.power_visible[n] = bool(e.value)
                                    cfg_now = load_config()
                                    cfg_now["power_visible"] = dict(self.power_visible)
                                    save_config(cfg_now)
                                    await load_and_render(self.current_range_key)
                                with ui.row().classes("items-center gap-0.5 px-2.5 py-0.5 rounded-full bg-slate-900/70 border border-slate-800"):
                                    ui.html(f'<span style="color:{c}; font-weight:bold; font-size:12px;">●</span>')
                                    ui.switch(n, value=self.power_visible.get(n, True), on_change=on_change).props("dense size=sm")
                            make_toggle()

                        with ui.row().classes("ml-auto gap-1.5 items-center flex-wrap"):
                            ui.label("Smoothing:").classes("text-xs text-slate-400 mr-0.5")
                            for label, s in [("No smoothing", 0), ("3 last", 3), ("5 last", 5)]:
                                def make_s_handler(sm: int = s):
                                    async def hnd():
                                        self.smoothing = sm
                                        cfg_now = load_config()
                                        cfg_now["smoothing"] = sm
                                        save_config(cfg_now)
                                        await load_and_render(self.current_range_key)
                                    return hnd
                                spec = smoothing_button_props(s, self.smoothing)
                                btn = ui.button(label, on_click=make_s_handler()).props(spec["props"]).props(spec["data"])
                                if spec["classes"]:
                                    btn.classes(spec["classes"])
                                smoothing_buttons[s] = btn

                    self.auto_status = ui.label(
                        f"Auto-refreshing every {self.chart_refresh_interval}s"
                        if self.charts_auto_refresh_enabled
                        else "Auto-refresh PAUSED — use Refresh or range buttons to update"
                    ).classes("text-xs text-emerald-400")

                # Window KPI summary strip
                with ui.element("div").classes("grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5 w-full"):
                    for label, key, accent in [
                        ("Window PV", "pv", "text-amber-300"),
                        ("Peak PV", "peak_pv", "text-amber-200"),
                        ("Window Load", "load", "text-orange-300"),
                        ("Peak Load", "peak_load", "text-orange-200"),
                        ("Self-Sufficiency", "self", "text-emerald-300"),
                        ("Est. Grid Bill", "net", "text-sky-300"),
                    ]:
                        with ui.element("div").classes("sigen-card px-3.5 py-2.5 flex flex-col gap-0.5"):
                            lbl_el = ui.label(label).classes("text-[11px] text-slate-400")
                            if key == "net":
                                kpi_refs["net_label"] = lbl_el
                            kpi_refs[key] = ui.label("—").classes(f"text-base font-bold value-num {accent}")

                update_smoothing_buttons(self.smoothing)
                self.smoothing_defer = True
                chart_container = ui.column().classes("w-full gap-4")

                await load_and_render(self.current_range_key)

    async def show_summary(self) -> None:
        seq = self._reset_page("summary")
        t_status = get_current_tariff_status()
        avail_months = await get_available_months()
        if self.view_seq != seq or not self._is_alive():
            return

        period_options: Dict[str, str] = {"overview": "Overview (Rolling + YTD)"}
        for ym in avail_months:
            period_options[ym] = _month_label(ym)

        today_iso = get_local_now().date().isoformat()
        month_start_iso = get_local_now().date().replace(day=1).isoformat()
        suppress_period_change = [False]
        period_seq = [0]

        with self.main_content:
            with ui.column().classes("w-full max-w-[1600px] mx-auto px-4 sm:px-6 py-5 gap-5"):
                with ui.row().classes("w-full items-center justify-between flex-wrap gap-3 order-1"):
                    _page_header(
                        "Energy Summaries",
                        "Exact Time-of-Use Tauron calculations, Net-Metering/Net-Billing savings & past-period explorer",
                    )
                    with ui.row().classes(
                        "items-center gap-2 px-3 py-1.5 rounded-full bg-slate-900/80 border border-slate-700/70 flex-wrap"
                    ):
                        ui.element("span").style(f"width:8px;height:8px;border-radius:9999px;background:{t_status['color']};")
                        ui.label(
                            f"{t_status['tariff_short']} · {t_status['billing_short']} · Now: {t_status['zone_label']} ({t_status['buy_pln']:.2f} PLN)"
                        ).classes("text-xs font-medium text-slate-200 value-num")
                        ui.button("Change", on_click=self.show_settings).props("flat dense no-caps size=xs color=primary")

                # Period & Past Month Explorer Bar
                with ui.element("div").classes("sigen-card px-4 py-3 w-full"):
                    with ui.row().classes("w-full items-center justify-between gap-3 flex-wrap"):
                        with ui.row().classes("items-center gap-2 flex-wrap"):
                            ui.icon("history").classes("text-lg text-sky-400")
                            ui.label("Explore Period:").classes("text-xs font-semibold text-slate-300")
                            prev_btn = ui.button(icon="chevron_left").props("flat dense round size=sm color=primary")
                            prev_btn.tooltip("Previous month")
                            period_sel = ui.select(
                                options=period_options,
                                value="overview",
                                label="Month / View",
                            ).props("dense outlined dark data-summary-period-select").classes("w-60")
                            next_btn = ui.button(icon="chevron_right").props("flat dense round size=sm color=primary")
                            next_btn.tooltip("Next month / Overview")

                        with ui.row().classes("items-center gap-2 flex-wrap"):
                            sum_from = ui.input(label="From", value=month_start_iso).props("dense outlined dark type=date").classes("w-40")
                            sum_to = ui.input(label="To", value=today_iso).props("dense outlined dark type=date").classes("w-40")
                            explore_btn = ui.button("Explore Range", icon="search").props("size=sm no-caps color=primary")
                            reset_btn = ui.button("Overview", icon="restart_alt").props("size=sm outline no-caps color=primary")

                summary_container = ui.column().classes("w-full gap-5")
                with summary_container:
                    ui.label("Loading summaries…").classes("text-sm text-slate-400")

                def _render_tariff_advisor_card(
                    tariff_cmp: List[Dict[str, Any]],
                    active_tid: str,
                    t_live: Dict[str, Any],
                    title_text: str,
                ) -> None:
                    if not tariff_cmp:
                        return
                    g11_bill = next((c["net_bill_pln"] for c in tariff_cmp if c["tariff_id"] == "tauron_g11"), 0.0)
                    best_tid = tariff_cmp[0]["tariff_id"]
                    with ui.element("div").classes("sigen-card p-4 w-full flex flex-col gap-3"):
                        with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("compare_arrows").classes("text-lg text-emerald-400")
                                ui.label(title_text).classes("text-base sm:text-lg font-semibold text-slate-100 section-title")
                            ui.label(f"2026 URE gross rates · {t_live['billing_short']}").classes("text-[11px] text-slate-400")

                        with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 w-full"):
                            for item in tariff_cmp:
                                is_best = item["tariff_id"] == best_tid
                                is_active = item["tariff_id"] == active_tid
                                diff_vs_g11 = round(g11_bill - item["net_bill_pln"], 2)
                                border_cls = (
                                    "border-emerald-500/60 bg-emerald-950/20"
                                    if is_best
                                    else ("border-sky-500/50 bg-sky-950/20" if is_active else "border-slate-800/90 bg-slate-900/60")
                                )
                                with ui.element("div").classes(f"p-3.5 rounded-xl border flex flex-col justify-between gap-2 {border_cls}"):
                                    with ui.row().classes("w-full items-center justify-between gap-1"):
                                        ui.label(item["name"]).classes("text-sm font-bold text-slate-100")
                                        with ui.row().classes("gap-1"):
                                            if is_best:
                                                ui.label("BEST FIT").classes("text-[10px] font-bold px-1.5 py-0.5 rounded bg-emerald-500/20 text-emerald-300")
                                            if is_active:
                                                ui.label("ACTIVE").classes("text-[10px] font-bold px-1.5 py-0.5 rounded bg-sky-500/20 text-sky-300")
                                    ui.label(f"{item['net_bill_pln']:+.2f} PLN").classes("text-xl font-bold text-slate-50 value-num")
                                    ui.label(
                                        f"Saved {item['savings_pln']:.2f} PLN vs grid-only"
                                    ).classes("text-[11px] text-emerald-300 value-num")
                                    if item["tariff_id"] == "tauron_g11":
                                        ui.label("Flat baseline tariff").classes("text-[11px] text-slate-400")
                                    elif diff_vs_g11 > 0:
                                        ui.label(f"Saves {diff_vs_g11:.2f} PLN vs G11").classes("text-[11px] text-teal-300 value-num")
                                    elif diff_vs_g11 < 0:
                                        ui.label(f"+{abs(diff_vs_g11):.2f} PLN more than G11").classes("text-[11px] text-amber-300 value-num")
                                    else:
                                        ui.label("Same as G11").classes("text-[11px] text-slate-400")

                def _add_hint(text: str):
                    q = ui.html(
                        '<div style="margin-left:4px;width:14px;height:14px;display:inline-flex;'
                        'align-items:center;justify-content:center;font-size:9px;font-weight:700;'
                        'border-radius:9999px;background:rgba(15,23,42,0.9);border:1px solid #475569;'
                        'color:#cbd5e1;cursor:help;">?</div>'
                    )
                    q.tooltip(text)
                    return q

                def _hero_tile(title: str, value: str, sub: str, accent: str, icon: str, icon_cls: str) -> None:
                    with ui.element("div").classes("sigen-card p-4 flex flex-col justify-between gap-2 relative overflow-hidden"):
                        ui.element("div").style(
                            f"position:absolute; top:0; left:0; right:0; height:2px; "
                            f"background: linear-gradient(90deg, {accent}, transparent 90%);"
                        )
                        with ui.row().classes("items-center justify-between"):
                            ui.label(title).classes("text-xs font-medium text-slate-400")
                            ui.icon(icon).classes(f"text-lg {icon_cls}")
                        ui.label(value).classes("text-xl sm:text-2xl font-bold text-slate-50 value-num")
                        ui.label(sub).classes("text-[11px] text-slate-400")

                def _open_opusty_bank_dialog(on_saved_reload: Callable[..., Any]) -> None:
                    cur_val = get_opusty_initial_bank_kwh()
                    with ui.dialog() as dlg, ui.card().classes(
                        "bg-slate-900 border border-slate-700/80 p-5 w-full max-w-md flex flex-col gap-3"
                    ):
                        ui.label("Starting Opusty Credit Bank (kWh)").classes("text-base font-semibold text-slate-100")
                        ui.label(
                            "Enter the unused Net-Metering kWh credit you already had banked in Mój Tauron / eLicznik "
                            "before this dashboard started logging (e.g. spring/early-summer PV surplus). "
                            "This credit automatically carries over month-by-month into autumn & winter."
                        ).classes("text-xs text-slate-400 leading-relaxed")
                        bank_inp = ui.number(
                            "Starting bank (kWh)",
                            value=cur_val,
                            min=0,
                            step=50,
                        ).props("outlined dense dark").classes("w-full")

                        async def _save_bank() -> None:
                            try:
                                nv = max(0.0, float(bank_inp.value or 0.0))
                            except (TypeError, ValueError):
                                ui.notify("Enter a valid non-negative number of kWh", type="warning")
                                return
                            c = load_config()
                            c["opusty_initial_bank_kwh"] = round(nv, 1)
                            save_config(c)
                            dlg.close()
                            ui.notify(f"Starting Opusty bank set to {nv:.0f} kWh", type="positive")
                            await on_saved_reload()

                        with ui.row().classes("w-full justify-end gap-2 pt-1"):
                            ui.button("Cancel", on_click=dlg.close).props("flat no-caps color=grey")
                            ui.button("Save & Recalculate", on_click=_save_bank, icon="save").props("no-caps color=primary")
                    dlg.open()

                async def load_custom_period(start_d: str, end_d: str, label: str) -> None:
                    period_seq[0] += 1
                    my_pseq = period_seq[0]
                    try:
                        summary_container.clear()
                        with summary_container:
                            ui.label(f"Loading {label}…").classes("text-sm text-slate-400")
                    except Exception:
                        return

                    cfg = load_config()
                    active_tid = get_active_tariff_id(cfg)
                    active_bm = get_active_billing_mode(cfg)
                    t_live = get_current_tariff_status(cfg=cfg)
                    nm_ratio = get_net_metering_ratio(active_bm, cfg)
                    init_bank = get_opusty_initial_bank_kwh(cfg)
                    s_utc, e_utc = _local_date_range_to_utc(start_d, end_d)

                    daily_rows, hourly_rows, monthly_12m = await asyncio.gather(
                        get_daily_range(start_d, end_d),
                        get_hourly_energy_range(s_utc, e_utc),
                        get_monthly_overview(12),
                    )
                    if self.view_seq != seq or period_seq[0] != my_pseq or not self._is_alive():
                        return

                    totals = {
                        "pv": round(sum(r["pv"] for r in daily_rows), 2),
                        "battery_discharge": round(sum(r["battery_discharge"] for r in daily_rows), 2),
                        "battery_charge": round(sum(r["battery_charge"] for r in daily_rows), 2),
                        "grid_import": round(sum(r["grid_import"] for r in daily_rows), 2),
                        "grid_export": round(sum(r["grid_export"] for r in daily_rows), 2),
                        "load": round(sum(r["load"] for r in daily_rows), 2),
                    }
                    totals["self_sufficiency_pct"] = compute_self_sufficiency_pct(totals["load"], totals["grid_import"])

                    carry_in = compute_opusty_bank_before_month(
                        start_d[:7], monthly_12m, nm_ratio, initial_bank_kwh=init_bank
                    )

                    if hourly_rows:
                        fin = compute_hourly_tou_financials(
                            hourly_rows,
                            tariff_id=active_tid,
                            billing_mode=active_bm,
                            cfg=cfg,
                            carry_in_credit_kwh=carry_in,
                            exact_totals=totals,
                        )
                    else:
                        buy_p, sell_p = get_current_prices_pln()
                        fin = compute_savings_and_co2(totals, buy_p, sell_p)
                        fin["is_net_metering"] = t_live["is_net_metering"]
                        fin["offset_kwh"] = 0.0
                        fin["carry_in_credit_kwh"] = carry_in
                        fin["carry_used_kwh"] = 0.0
                        fin["banked_credit_kwh"] = carry_in
                        fin["zone_import_share"] = {}
                    fin["co2_avoided_kg"] = round(totals["pv"] * 0.65, 2)
                    fin["avoided_import_kwh"] = round(max(0.0, totals["load"] - totals["grid_import"]), 2)

                    tariff_cmp = (
                        compare_tauron_tariffs_from_hourly(
                            hourly_rows,
                            cfg=cfg,
                            billing_mode=active_bm,
                            carry_in_credit_kwh=carry_in,
                            exact_totals=totals,
                        )
                        if hourly_rows
                        else []
                    )

                    async def _reload_this_custom() -> None:
                        await load_custom_period(start_d, end_d, label)

                    try:
                        summary_container.clear()
                    except Exception:
                        return

                    try:
                        with summary_container:
                            # Deep-Dive Banner with "Open in Charts" bridge
                            with ui.element("div").classes("sigen-card p-5 w-full flex flex-col gap-3.5 border-sky-500/35"):
                                with ui.row().classes("w-full items-center justify-between flex-wrap gap-3 order-1"):
                                    with ui.column().classes("gap-0.5"):
                                        with ui.row().classes("items-center gap-2.5 flex-wrap"):
                                            ui.icon("calendar_month").classes("text-xl text-sky-400")
                                            ui.label(label).classes("text-xl font-bold text-slate-50")
                                            ui.label(f"{start_d} → {end_d} · {len(daily_rows)} days").classes(
                                                "text-xs px-2.5 py-0.5 rounded-full bg-slate-800/90 text-slate-300 border border-slate-700/60 value-num"
                                            )
                                        zshares = fin.get("zone_import_share") or {}
                                        if t_live["is_tou"] and zshares:
                                            share_txt = " · ".join(
                                                f"{ZONE_SHORT_NAMES.get(zk, zk)} {pct:.0f}%"
                                                for zk, pct in zshares.items()
                                            )
                                            ui.label(f"Grid import by {t_live['tariff_short']} zone: {share_txt}").classes(
                                                "text-xs text-slate-400 value-num"
                                            )
                                    with ui.row().classes("items-center gap-2 flex-wrap"):
                                        if t_live["is_net_metering"]:
                                            bank_btn_lbl = (
                                                f"Opusty Bank: {init_bank:.0f} kWh"
                                                if init_bank > 0.01
                                                else "Set Opusty Bank"
                                            )
                                            ui.button(
                                                bank_btn_lbl,
                                                on_click=lambda: _open_opusty_bank_dialog(_reload_this_custom),
                                                icon="account_balance",
                                            ).props("size=sm outline no-caps color=secondary data-opusty-bank-btn")

                                        async def _jump_charts() -> None:
                                            await self.open_charts_range(start_d, end_d, label)

                                        ui.button("Open in Charts", on_click=_jump_charts, icon="show_chart").props(
                                            "size=sm no-caps color=primary data-open-in-charts"
                                        )
                                        ui.button("Back to Overview", on_click=select_overview, icon="arrow_back").props(
                                            "size=sm outline no-caps color=primary"
                                        )

                                if not daily_rows:
                                    ui.label("No recorded telemetry for this period.").classes("text-sm text-amber-300 py-2")
                                else:
                                    # 4 Financial & Impact Hero Tiles for this period
                                    with ui.element("div").classes("grid grid-cols-2 lg:grid-cols-4 gap-3 w-full"):
                                        net_bill = fin.get("net_bill_pln", 0.0)
                                        banked = fin.get("banked_credit_kwh", 0.0)
                                        carry_used = fin.get("carry_used_kwh", 0.0)
                                        if fin.get("is_net_metering"):
                                            parts_sub = [f"Opusty offset {fin.get('offset_kwh', 0.0):.1f} kWh"]
                                            if carry_used > 0.05:
                                                parts_sub.append(f"incl. {carry_used:.0f} kWh bank")
                                            if banked > 0.05:
                                                parts_sub.append(f"bank left {banked:.1f} kWh")
                                            elif net_bill > 0.05 and init_bank <= 0.01:
                                                parts_sub.append("logged months only (set bank if spring surplus)")
                                            bill_sub = " · ".join(parts_sub)
                                        else:
                                            bill_sub = f"Import {fin.get('grid_cost_pln', 0.0):.2f} − Export {fin.get('export_revenue_pln', 0.0):.2f} PLN"
                                        _hero_tile(
                                            f"Est. Grid Bill ({t_live['tariff_short']})",
                                            f"{net_bill:+.2f} PLN" if net_bill > 0.005 else "0.00 PLN",
                                            bill_sub,
                                            "#10b981" if net_bill <= 0.005 else "#38bdf8",
                                            "receipt_long",
                                            "text-emerald-400" if net_bill <= 0.005 else "text-sky-400",
                                        )
                                        _hero_tile(
                                            "Saved vs Grid-Only",
                                            f"{fin.get('savings_pln', 0.0):.2f} PLN",
                                            f"Grid-only bill: {fin.get('baseline_bill_pln', 0.0):.0f} PLN ({t_live['billing_short']})",
                                            "#10b981", "savings", "text-emerald-400",
                                        )
                                        _hero_tile(
                                            "Self-Sufficiency",
                                            f"{totals['self_sufficiency_pct']:.1f}%",
                                            f"{fin.get('avoided_import_kwh', 0.0):.1f} kWh grid import avoided",
                                            "#06b6d4", "eco", "text-cyan-400",
                                        )
                                        _hero_tile(
                                            "Solar Generated",
                                            f"{totals['pv']:.1f} kWh",
                                            f"🌿 {fin.get('co2_avoided_kg', 0.0):.1f} kg CO₂ avoided",
                                            "#f59e0b", "wb_sunny", "text-amber-400",
                                        )

                                    # 6 Energy Metric Chips
                                    with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5 w-full"):
                                        metrics = [
                                            (f"☀️ PV: {totals['pv']:.2f} kWh", "Total solar energy produced during this period.", "text-amber-300"),
                                            (f"🔋 Bat used: {totals['battery_discharge']:.2f} kWh", "Total energy discharged from battery.", "text-emerald-300"),
                                            (f"🔋 Bat charged: {totals['battery_charge']:.2f} kWh", "Total energy charged into battery.", "text-cyan-300"),
                                            (f"⬇️ Grid in: {totals['grid_import']:.2f} kWh", "Total energy imported from grid.", "text-sky-300"),
                                            (f"⬆️ Grid out: {totals['grid_export']:.2f} kWh", "Total energy exported to grid.", "text-rose-300"),
                                            (f"🏠 Load: {totals['load']:.2f} kWh", "Total household consumption.", "text-orange-300"),
                                        ]
                                        for text_val, tip, color_cls in metrics:
                                            with ui.row().classes(
                                                "items-center justify-between gap-2 px-3 py-2 rounded-lg "
                                                "bg-slate-900/70 border border-slate-800/90 flex-nowrap"
                                            ):
                                                ui.label(text_val).classes(f"text-xs sm:text-sm font-medium value-num whitespace-nowrap {color_cls}")
                                                _add_hint(tip)

                            if daily_rows:
                                # Daily Energy Chart for the selected month / range
                                with ui.element("div").classes("sigen-card p-4 w-full"):
                                    with ui.row().classes("w-full items-center justify-between flex-wrap gap-2 mb-1"):
                                        with ui.row().classes("items-center gap-2"):
                                            ui.icon("bar_chart").classes("text-lg text-sky-400")
                                            ui.label(f"Daily Energy Breakdown — {label}").classes(
                                                "text-base sm:text-lg font-semibold text-slate-100 section-title"
                                            )
                                        ui.label("PV · Grid Import/Export · Load · Self-Sufficiency %").classes("text-[11px] text-slate-400")
                                    _plotly(create_daily_history_chart(daily_rows, title=f"Daily Energy — {label}"))

                                # Tauron Tariff Advisor for this exact period
                                _render_tariff_advisor_card(
                                    tariff_cmp,
                                    active_tid,
                                    t_live,
                                    f"Tauron Tariff Advisor ({label} — Exact Hourly ToU)",
                                )
                    except Exception as render_err:
                        logger.warning(f"custom summary render skipped: {render_err}")

                async def load_overview() -> None:
                    period_seq[0] += 1
                    my_pseq = period_seq[0]
                    cfg = load_config()
                    active_tid = get_active_tariff_id(cfg)
                    active_bm = get_active_billing_mode(cfg)
                    t_live = get_current_tariff_status(cfg=cfg)
                    nm_ratio = get_net_metering_ratio(active_bm, cfg)
                    init_bank = get_opusty_initial_bank_kwh(cfg)
                    bounds = compute_period_boundaries()
                    now_loc = get_local_now()
                    days_ytd = max(31, (now_loc.date() - now_loc.date().replace(month=1, day=1)).days + 2)

                    raw_summaries, daily_30d, monthly_12m, hourly_ytd, today_live = await asyncio.gather(
                        get_multi_period_summaries(),
                        get_daily_history(30),
                        get_monthly_overview(12),
                        get_hourly_energy_buckets(days_ytd),
                        get_today_live_insights(),
                    )
                    if self.view_seq != seq or period_seq[0] != my_pseq or not self._is_alive():
                        return

                    cutoff_30d = now_loc - timedelta(days=30)
                    hourly_30d = [b for b in hourly_ytd if b["dt_local"] >= cutoff_30d]
                    tariff_cmp = compare_tauron_tariffs_from_hourly(hourly_30d, cfg=cfg, billing_mode=active_bm) if hourly_30d else []

                    bounds_map = {lbl: (s_utc, e_utc) for lbl, s_utc, e_utc in bounds}
                    month_carry_in = compute_opusty_bank_before_month(
                        now_loc.strftime("%Y-%m"), monthly_12m, nm_ratio, initial_bank_kwh=init_bank
                    )

                    def _period_financials(raw_label: str, summary: Dict[str, Any]) -> Dict[str, Any]:
                        if raw_label == "Today" and today_live.get("tou_financials"):
                            fin = dict(today_live["tou_financials"])
                            fin["co2_avoided_kg"] = round(float(summary.get("pv", 0.0)) * 0.65, 2)
                            fin["avoided_import_kwh"] = round(max(0.0, float(summary.get("load", 0.0)) - float(summary.get("grid_import", 0.0))), 2)
                            return fin

                        s_utc, e_utc = bounds_map[raw_label]
                        slice_h = [b for b in hourly_ytd if s_utc <= b["dt_utc"] <= e_utc]
                        if slice_h:
                            c_in = init_bank if raw_label == "Year" else (month_carry_in if raw_label == "Month" else 0.0)
                            fin = compute_hourly_tou_financials(
                                slice_h,
                                tariff_id=active_tid,
                                billing_mode=active_bm,
                                cfg=cfg,
                                carry_in_credit_kwh=c_in,
                                exact_totals=summary,
                            )
                            fin["co2_avoided_kg"] = round(float(summary.get("pv", 0.0)) * 0.65, 2)
                            fin["avoided_import_kwh"] = round(max(0.0, float(summary.get("load", 0.0)) - float(summary.get("grid_import", 0.0))), 2)
                            return fin

                        buy_p, sell_p = get_current_prices_pln()
                        fb = compute_savings_and_co2(summary, buy_p, sell_p)
                        fb["is_net_metering"] = t_live["is_net_metering"]
                        fb["offset_kwh"] = 0.0
                        fb["banked_credit_kwh"] = 0.0
                        fb["zone_import_share"] = {}
                        return fb

                    period_fins = {lbl: _period_financials(lbl, s) for lbl, s in raw_summaries}
                    year_summary = next((s for lbl, s in raw_summaries if lbl == "Year"), {})
                    year_fin = period_fins.get("Year", {})

                    try:
                        summary_container.clear()
                    except Exception:
                        return

                    try:
                        with summary_container:
                            # Top Financial & Impact Hero (Year-to-date)
                            with ui.element("div").classes("grid grid-cols-2 lg:grid-cols-4 gap-3 w-full"):
                                _hero_tile(
                                    "Saved This Year",
                                    f"{year_fin.get('savings_pln', 0.0):.2f} PLN",
                                    f"Grid-only bill: {year_fin.get('baseline_bill_pln', 0.0):.0f} PLN ({t_live['tariff_short']} · {t_live['billing_short']})",
                                    "#10b981", "savings", "text-emerald-400",
                                )
                                _hero_tile(
                                    "Year Self-Sufficiency",
                                    f"{year_summary.get('self_sufficiency_pct', 0.0):.1f}%",
                                    f"{year_fin.get('avoided_import_kwh', 0.0):.0f} kWh grid import avoided",
                                    "#06b6d4", "eco", "text-cyan-400",
                                )
                                if year_fin.get("is_net_metering"):
                                    export_sub = f"Opusty credit used: {year_fin.get('offset_kwh', 0.0):.0f} kWh ({year_fin.get('export_revenue_pln', 0.0):.0f} PLN)"
                                else:
                                    export_sub = f"Export revenue: {year_fin.get('export_revenue_pln', 0.0):.2f} PLN"
                                _hero_tile(
                                    "Solar Generated (YTD)",
                                    f"{year_summary.get('pv', 0.0):.1f} kWh",
                                    export_sub,
                                    "#f59e0b", "wb_sunny", "text-amber-400",
                                )
                                _hero_tile(
                                    "CO₂ Avoided (YTD)",
                                    f"{year_fin.get('co2_avoided_kg', 0.0):.1f} kg",
                                    "Based on 0.65 kg CO₂/kWh Polish grid factor",
                                    "#14b8a6", "forest", "text-teal-400",
                                )

                            # Tauron Tariff Advisor (Last 30 Days actual hourly profile)
                            _render_tariff_advisor_card(
                                tariff_cmp,
                                active_tid,
                                t_live,
                                "Tauron Tariff Advisor (Last 30 Days — Exact Hourly ToU)",
                            )

                            # 12-Month Overview & Running Opusty Credit Bank Chart + Quick Month Jump Pills
                            if monthly_12m:
                                with ui.element("div").classes("sigen-card p-4 w-full flex flex-col gap-2"):
                                    with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                                        with ui.row().classes("items-center gap-2"):
                                            ui.icon("date_range").classes("text-lg text-cyan-400")
                                            chart_hdr = (
                                                "Monthly Overview & Opusty Credit Bank"
                                                if nm_ratio is not None
                                                else "Monthly Energy Overview"
                                            )
                                            ui.label(chart_hdr).classes("text-base sm:text-lg font-semibold text-slate-100 section-title")
                                        with ui.row().classes("items-center gap-2 flex-wrap"):
                                            if nm_ratio is not None:
                                                ov_bank_lbl = (
                                                    f"Starting Bank: {init_bank:.0f} kWh"
                                                    if init_bank > 0.01
                                                    else "Set Opusty Bank"
                                                )
                                                ui.button(
                                                    ov_bank_lbl,
                                                    on_click=lambda: _open_opusty_bank_dialog(load_overview),
                                                    icon="account_balance",
                                                ).props("size=xs outline no-caps color=secondary data-opusty-bank-btn")
                                            ui.label("Click any month pill below for a full deep-dive").classes("text-[11px] text-slate-400")
                                    _plotly(create_monthly_overview_chart(monthly_12m, nm_ratio=nm_ratio, initial_bank_kwh=init_bank))
                                    with ui.row().classes("w-full gap-1.5 items-center flex-wrap pt-1"):
                                        ui.label("Jump to month:").classes("text-[11px] text-slate-400 mr-1")
                                        for mrow in monthly_12m:
                                            ym_m = mrow["month"]
                                            def _make_month_jump(target_ym: str = ym_m):
                                                async def _go():
                                                    await select_month(target_ym)
                                                return _go
                                            ui.button(
                                                _month_short_label(ym_m),
                                                on_click=_make_month_jump(),
                                            ).props(f"size=xs outline no-caps color=primary data-month-pill={ym_m}")

                            # 30-Day Daily Energy History Chart
                            with ui.element("div").classes("sigen-card p-4 w-full"):
                                with ui.row().classes("w-full items-center justify-between flex-wrap gap-2 mb-1"):
                                    with ui.row().classes("items-center gap-2"):
                                        ui.icon("calendar_month").classes("text-lg text-sky-400")
                                        ui.label("Daily Energy History (Last 30 Days)").classes("text-base sm:text-lg font-semibold text-slate-100 section-title")
                                    ui.label("PV · Grid Import/Export · Load · Self-Sufficiency %").classes("text-[11px] text-slate-400")
                                _plotly(create_daily_history_chart(daily_30d, title="Daily Energy History (Last 30 Days)"))

                            # Detailed Period Cards (Today, Yesterday, This Week, This Month, This Year)
                            for raw_label, summary in raw_summaries:
                                name = SUMMARY_LABEL_MAP.get(raw_label, raw_label)
                                fin = period_fins[raw_label]

                                with ui.element("div").classes("sigen-card p-5 w-full flex flex-col gap-3.5"):
                                    display_name = name
                                    ds = summary.get("data_start")
                                    if ds:
                                        try:
                                            ds_loc = to_local(ds) if getattr(ds, "tzinfo", None) else ds
                                            display_name = f"{name} (since {ds_loc.strftime('%Y-%m-%d')})"
                                        except Exception:
                                            display_name = f"{name} (since {ds.strftime('%Y-%m-%d')})"

                                    with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                                        with ui.row().classes("items-center gap-2.5 flex-wrap"):
                                            ui.label(display_name).classes("text-lg font-semibold text-sky-400")
                                            zshares = fin.get("zone_import_share") or {}
                                            if t_live["is_tou"] and zshares:
                                                share_txt = " · ".join(
                                                    f"{ZONE_SHORT_NAMES.get(zk, zk)} {pct:.0f}%"
                                                    for zk, pct in zshares.items()
                                                )
                                                ui.label(f"Import zones: {share_txt}").classes(
                                                    "text-[11px] px-2 py-0.5 rounded-full bg-slate-800/90 text-slate-300 border border-slate-700/60 value-num"
                                                )
                                        with ui.row().classes("items-center gap-2 flex-wrap"):
                                            with ui.row().classes(
                                                "items-center gap-1 px-2.5 py-1 rounded-full "
                                                "bg-teal-500/15 border border-teal-500/30"
                                            ):
                                                ui.label(f"💰 Saved {fin['savings_pln']:.2f} PLN").classes(
                                                    "text-xs font-semibold text-teal-300 value-num"
                                                )
                                            with ui.row().classes(
                                                "items-center gap-1 px-3 py-1 rounded-full "
                                                "bg-emerald-500/15 border border-emerald-500/30"
                                            ):
                                                ui.label(f"♻️ Self: {summary['self_sufficiency_pct']:.2f}%").classes(
                                                    "text-xs font-semibold text-emerald-300 value-num"
                                                )
                                                _add_hint("Self-sufficiency: % of household load covered without grid import. Formula: (1 − Grid import / Load) × 100.")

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
                                                _add_hint(tip)

                                    net = fin["net_bill_pln"]
                                    net_cls = "text-emerald-400" if net <= 0 else "text-slate-300"
                                    with ui.row().classes("items-center justify-between pt-2 border-t border-slate-800/80 flex-wrap gap-2"):
                                        with ui.row().classes("items-center gap-1"):
                                            if fin.get("is_net_metering"):
                                                banked = fin.get("banked_credit_kwh", 0.0)
                                                bank_str = f" • banked credit +{banked:.2f} kWh" if banked > 0.01 else ""
                                                ui.label(
                                                    f"💰 Est. bill {net:.2f} PLN • Opusty offset {fin.get('offset_kwh', 0.0):.2f} kWh ({fin['export_revenue_pln']:.2f} PLN){bank_str}"
                                                ).classes(f"text-xs font-medium value-num {net_cls}")
                                                _add_hint(
                                                    f"Net-Metering ({int((fin.get('nm_ratio') or 0.8)*100)}%): exported kWh create free grid recovery credit balanced per {t_live['tariff_short']} zone first, then across remaining zones."
                                                )
                                            else:
                                                ui.label(
                                                    f"💰 Est. cost {fin['grid_cost_pln']:.2f} PLN • revenue {fin['export_revenue_pln']:.2f} PLN • net {net:+.2f} PLN"
                                                ).classes(f"text-xs font-medium value-num {net_cls}")
                                                _add_hint("Net-Billing: Cost = per-zone Grid import × tariff rate. Revenue = Grid export × export rate. Net = cost − revenue.")
                                        ui.label(f"🌿 {fin.get('co2_avoided_kg', 0.0):.1f} kg CO₂ avoided").classes("text-xs text-slate-400 value-num")
                    except Exception as render_err:
                        logger.warning(f"summary content render skipped: {render_err}")

                async def select_overview() -> None:
                    suppress_period_change[0] = True
                    try:
                        period_sel.value = "overview"
                    finally:
                        suppress_period_change[0] = False
                    await load_overview()

                async def select_month(ym: str) -> None:
                    if ym not in period_options:
                        return
                    s_d, e_d = _month_date_bounds(ym)
                    suppress_period_change[0] = True
                    try:
                        period_sel.value = ym
                        sum_from.value = s_d
                        sum_to.value = e_d
                    finally:
                        suppress_period_change[0] = False
                    await load_custom_period(s_d, e_d, _month_label(ym))

                async def on_period_select(e) -> None:
                    if suppress_period_change[0]:
                        return
                    val = str(e.value or "overview")
                    if val == "overview":
                        await load_overview()
                    else:
                        await select_month(val)

                async def step_month(delta: int) -> None:
                    # avail_months is descending: [2026-12, 2026-11, ..., 2026-07]
                    # delta = -1 -> older month (higher index); delta = +1 -> newer month (lower index)
                    if not avail_months:
                        return
                    cur = str(period_sel.value or "overview")
                    if cur == "overview":
                        target = avail_months[0] if delta < 0 else avail_months[0]
                        await select_month(target)
                        return
                    if cur in avail_months:
                        idx = avail_months.index(cur)
                        new_idx = idx - delta  # delta=-1 => idx+1 (older); delta=+1 => idx-1 (newer)
                        if new_idx < 0:
                            await select_overview()
                        elif new_idx < len(avail_months):
                            await select_month(avail_months[new_idx])

                async def on_explore_custom() -> None:
                    s_raw = str(sum_from.value or "").strip()
                    e_raw = str(sum_to.value or "").strip()
                    try:
                        sd = date.fromisoformat(s_raw)
                        ed = date.fromisoformat(e_raw)
                        if ed < sd:
                            sd, ed = ed, sd
                            sum_from.value = sd.isoformat()
                            sum_to.value = ed.isoformat()
                    except Exception:
                        ui.notify("Enter valid From / To dates (YYYY-MM-DD)", type="warning")
                        return
                    lbl = sd.isoformat() if sd == ed else f"{sd.isoformat()} → {ed.isoformat()}"
                    await load_custom_period(sd.isoformat(), ed.isoformat(), lbl)

                async def _click_prev() -> None:
                    await step_month(-1)

                async def _click_next() -> None:
                    await step_month(1)

                period_sel.on_value_change(on_period_select)
                prev_btn.on_click(_click_prev)
                next_btn.on_click(_click_next)
                explore_btn.on_click(on_explore_custom)
                reset_btn.on_click(select_overview)

                self.pending_summary_load = load_overview
                self.summary_defer = True

    async def show_raw_data(self) -> None:
        seq = self._reset_page("raw")

        with self.main_content:
            with ui.column().classes("w-full max-w-[1600px] mx-auto px-4 sm:px-6 py-5 gap-4"):
                with ui.row().classes("w-full items-center justify-between flex-wrap gap-3 order-1"):
                    _page_header("Raw Measurements", "Latest 300 telemetry samples stored in SQLite")
                    actions_row = ui.row().classes("gap-2")

                table_container = ui.element("div").classes("sigen-card p-3 w-full overflow-x-auto")

                async def load_table() -> None:
                    rows = await get_recent_raw(300)
                    if self.view_seq != seq or not self._is_alive():
                        return
                    table_container.clear()
                    if not rows:
                        with table_container:
                            ui.label("No data yet.").classes("text-slate-400 p-4")
                        return

                    has_voltage = any(
                        r.get("battery_voltage") is not None and 150.0 <= float(r["battery_voltage"]) <= 1000.0
                        for r in rows
                    )
                    has_temp = any(
                        r.get("inverter_temp") is not None and -15.0 <= float(r["inverter_temp"]) <= 110.0
                        for r in rows
                    )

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
                                fr["timestamp"] = to_local(_parse_stored_ts(fr["timestamp"])).strftime("%Y-%m-%d %H:%M:%S")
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
                    ui.button("Refresh", on_click=load_table, icon="refresh").props("outline color=primary no-caps size=sm")

                await load_table()

    async def show_maintenance(self) -> None:
        seq = self._reset_page("maintenance")

        with self.main_content:
            with ui.column().classes("w-full max-w-[1600px] mx-auto px-4 sm:px-6 py-5 gap-5"):
                with ui.row().classes("w-full items-center justify-between flex-wrap gap-3 order-1"):
                    _page_header("Maintenance & Aggregation History", "Incremental daily energy & coarse power downsampling status")
                    buttons_container = ui.row().classes("gap-2")

                status_container = ui.element("div").classes("sigen-card p-4 w-full flex flex-wrap gap-2.5 items-center")
                runs_container = ui.element("div").classes("sigen-card p-4 w-full flex flex-col gap-3")
                chart_container = ui.element("div").classes("sigen-card p-4 w-full flex flex-col gap-2")

                force_btn: Any = None

                async def load_maintenance_data() -> None:
                    runs = await get_aggregation_runs(100)
                    if self.view_seq != seq or not self._is_alive():
                        return

                    status_container.clear()
                    with status_container:
                        if runs:
                            last = runs[0]
                            last_time = last.get("run_timestamp", "")
                            try:
                                last_str = to_local(_parse_stored_ts(last_time)).strftime("%Y-%m-%d %H:%M:%S")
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
                                        ts_str = to_local(_parse_stored_ts(ts_str)).strftime("%Y-%m-%d %H:%M:%S")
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
                                _plotly(create_maintenance_chart(runs))
                            except Exception as chart_err:
                                ui.label(f"Chart error: {chart_err}").classes("text-red-400")

                async def force_run() -> None:
                    if self.maintenance_running:
                        ui.notify("Aggregation run already in progress", type="warning")
                        return
                    self.maintenance_running = True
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
                        self.maintenance_running = False
                        if force_btn:
                            try:
                                force_btn.enable()
                            except Exception:
                                pass

                with buttons_container:
                    ui.button("Refresh", on_click=load_maintenance_data, icon="refresh").props("size=sm no-caps color=primary")
                    force_btn = ui.button("Force Run Now", on_click=force_run, icon="play_arrow").props("size=sm outline no-caps color=primary")

                await load_maintenance_data()

    def show_settings(self) -> None:
        self._reset_page("settings")

        with self.main_content:
            with ui.column().classes("w-full max-w-[880px] mx-auto px-4 sm:px-6 py-5 gap-5"):
                _page_header("Settings", "Modbus TCP connection, polling cadence, Tauron tariff & prosumer billing model")

                cfg = load_config()

                with ui.element("div").classes("sigen-card p-5 w-full flex flex-col gap-4"):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("lan").classes("text-lg text-sky-400")
                        ui.label("Modbus TCP Connection").classes("text-base font-semibold text-slate-100")

                    with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-4 gap-3 w-full"):
                        ip = ui.input("SigenStor IP", value=cfg["ip"]).props("outlined dense dark")
                        port = ui.number("Port", value=cfg["port"], min=1, max=65535).props("outlined dense dark")
                        slave = ui.number("Plant Slave ID", value=cfg["slave_id"], min=1, max=247).props("outlined dense dark")
                        inv_slave = ui.number("Inverter Slave ID", value=cfg.get("inverter_slave_id", 1), min=0, max=246).props("outlined dense dark")

                    with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-2 gap-3 w-full"):
                        interval = ui.number("Poll interval (s)", value=cfg["poll_interval"], min=2, max=300).props("outlined dense dark")
                        bat_cap = ui.number("Battery capacity (kWh)", value=cfg.get("battery_capacity_kwh", 18.0), min=0.1, step=0.1).props("outlined dense dark")

                with ui.element("div").classes("sigen-card p-5 w-full flex flex-col gap-4"):
                    with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("payments").classes("text-lg text-emerald-400")
                            ui.label("Polish Tauron Tariff & Prosumer Billing").classes("text-base font-semibold text-slate-100")
                        ui.label("2026 URE gross rates · Auto ToU").classes(
                            "text-[11px] px-2 py-0.5 rounded-full bg-slate-800/90 text-slate-400 border border-slate-700/60"
                        )

                    tariff_options = {k: v["name"] for k, v in TAURON_TARIFFS.items()}
                    billing_options = {k: v["name"] for k, v in BILLING_MODES.items()}
                    current_tid = get_active_tariff_id(cfg)
                    current_bm = get_active_billing_mode(cfg)
                    rcem_now_pln = get_rcem_sell_price_pln()

                    with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-2 gap-3 w-full"):
                        tariff_select = ui.select(
                            options=tariff_options,
                            value=current_tid,
                            label="Active Electricity Tariff",
                        ).props("outlined dense dark")
                        billing_select = ui.select(
                            options=billing_options,
                            value=current_bm,
                            label="Prosumer Billing System",
                        ).props("outlined dense dark")

                    tariff_preview = ui.column().classes("w-full gap-2")

                    # Custom price containers (only shown when Custom tariff or Fixed net-billing is chosen)
                    custom_prices_row = ui.element("div").classes("grid grid-cols-1 sm:grid-cols-2 gap-3 w-full")
                    with custom_prices_row:
                        buy_wrap = ui.column().classes("w-full gap-0")
                        with buy_wrap:
                            buy_price = ui.number("Custom buy price (grosze/kWh)", value=cfg.get("buy_price_grosze", 100), min=0, step=1).props("outlined dense dark").classes("w-full")
                        sell_wrap = ui.column().classes("w-full gap-0")
                        with sell_wrap:
                            sell_price = ui.number("Custom sell price (grosze/kWh)", value=cfg.get("sell_price_grosze", 54), min=0, step=1).props("outlined dense dark").classes("w-full")

                    opusty_bank_wrap = ui.column().classes("w-full gap-1")
                    with opusty_bank_wrap:
                        opusty_bank_input = ui.number(
                            "Starting Opusty Credit Bank (kWh before first logged month)",
                            value=cfg.get("opusty_initial_bank_kwh", 0.0),
                            min=0,
                            step=50,
                        ).props("outlined dense dark").classes("w-full")
                        ui.label(
                            "Optional: enter unused Net-Metering kWh carried over from spring/earlier months in Mój Tauron / eLicznik."
                        ).classes("text-[11px] text-slate-400")

                    def _refresh_tariff_ui() -> None:
                        tid = tariff_select.value or "tauron_g11"
                        bm = billing_select.value or "net_metering_80"
                        t_spec = TAURON_TARIFFS.get(tid, TAURON_TARIFFS["custom"])
                        b_spec = BILLING_MODES.get(bm, BILLING_MODES["net_metering_80"])

                        # Show flat buy price ONLY for Custom tariff (G11/G12/G12w/G13 use automatic URE zone prices!)
                        buy_wrap.set_visibility(tid == "custom")
                        # Show flat sell price ONLY for Net-Billing (Fixed sell rate)
                        sell_wrap.set_visibility(bm == "net_billing_fixed")
                        custom_prices_row.set_visibility(tid == "custom" or bm == "net_billing_fixed")
                        # Show starting Opusty bank input for Net-Metering modes
                        opusty_bank_wrap.set_visibility(bm in ("net_metering_80", "net_metering_70"))

                        tariff_preview.clear()
                        with tariff_preview:
                            with ui.element("div").classes("p-3.5 rounded-xl bg-slate-900/75 border border-slate-800/90 flex flex-col gap-2"):
                                ui.label(t_spec["description"]).classes("text-xs text-slate-300")
                                zones = t_spec.get("zones") or {}
                                if zones:
                                    with ui.row().classes("gap-2 flex-wrap"):
                                        for _zk, (z_lbl, z_price, z_col) in zones.items():
                                            with ui.row().classes(
                                                "items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-950/80 border border-slate-800"
                                            ):
                                                ui.element("span").style(f"width:7px;height:7px;border-radius:9999px;background:{z_col};")
                                                ui.label(f"{z_lbl}: {z_price:.2f} PLN/kWh").classes("text-xs font-semibold text-slate-100 value-num")
                                ui.element("div").classes("w-full h-px bg-slate-800/80")
                                b_note = b_spec["description"]
                                if bm == "net_billing_rcem":
                                    b_note += f" (Latest month ×1.23: {rcem_now_pln:.2f} PLN/kWh)."
                                ui.label(f"{b_spec['short']}: {b_note}").classes("text-xs text-emerald-300/90")

                    tariff_select.on_value_change(lambda _e: _refresh_tariff_ui())
                    billing_select.on_value_change(lambda _e: _refresh_tariff_ui())
                    _refresh_tariff_ui()

                    ui.label(
                        "Tip: For Tauron G11/G12/G12w/G13, all zone prices are pulled automatically (no flat rate override needed). "
                        "Includes Polish statutory holidays & summer/winter G13 peak schedules in Europe/Warsaw time."
                    ).classes("text-xs text-slate-400")

                def _parse_settings() -> Optional[Dict[str, Any]]:
                    ip_val = (ip.value or "").strip()
                    if not ip_val:
                        ui.notify("SigenStor IP cannot be empty", type="negative")
                        return None
                    try:
                        port_val = int(port.value)
                        slave_val = int(slave.value)
                        inv_slave_val = int(inv_slave.value if inv_slave.value is not None else cfg.get("inverter_slave_id", 1))
                        interval_val = int(interval.value)
                        buy_val = int(buy_price.value if buy_price.value is not None else cfg.get("buy_price_grosze", 100))
                        sell_val = int(sell_price.value if sell_price.value is not None else cfg.get("sell_price_grosze", 54))
                        cap_val = float(bat_cap.value)
                        opusty_bank_val = max(0.0, float(opusty_bank_input.value if opusty_bank_input.value is not None else cfg.get("opusty_initial_bank_kwh", 0.0)))
                    except (TypeError, ValueError):
                        ui.notify("All numeric settings must be valid numbers", type="negative")
                        return None
                    if not (1 <= port_val <= 65535):
                        ui.notify("Port must be between 1 and 65535", type="negative")
                        return None
                    if not (1 <= slave_val <= 247):
                        ui.notify("Slave ID must be between 1 and 247", type="negative")
                        return None
                    if not (0 <= inv_slave_val <= 246):
                        ui.notify("Inverter Slave ID must be between 0 and 246 (0 disables inverter diagnostics)", type="negative")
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
                        "inverter_slave_id": inv_slave_val,
                        "poll_interval": interval_val,
                        "buy_price_grosze": buy_val,
                        "sell_price_grosze": sell_val,
                        "tariff_id": tariff_select.value or "tauron_g11",
                        "billing_mode": billing_select.value or "net_metering_80",
                        "use_rcem_sell": (billing_select.value == "net_billing_rcem"),
                        "battery_capacity_kwh": cap_val,
                        "opusty_initial_bank_kwh": round(opusty_bank_val, 1),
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
                    if not save_config(updated):
                        ui.notify("Failed to write config.json — check container logs/permissions", type="negative")
                        return
                    invalidate_today_cache()
                    ui.notify("Config saved. Restarting poller...", type="info")
                    await poller.start()
                    ui.notify("Settings applied (tariff & poller updated)", type="positive")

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

    def mount(self) -> None:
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

        self.build_sidebar()
        self.main_content = ui.column().classes("w-full")

        drawer_toggle_js = f"() => {{ const d = getElement({self.sidebar_drawer.id}); if (d) d.toggle(); }}"
        with ui.header().classes("sigen-header text-slate-100 items-center px-3 py-2"):
            btn_menu = (
                ui.button(icon="menu")
                .props('flat round dense color=white aria-label="Open menu"')
                .classes("menu-toggle q-mr-sm")
            )
            btn_menu.on("click", js_handler=drawer_toggle_js)
            ui.label(APP_TITLE).classes("text-sm sm:text-base font-semibold tracking-tight text-slate-100")

        self.show_dashboard()

        ui.timer(3.0, self.update_live_dashboard)
        ui.timer(0.6, self.update_live_dashboard, once=True)
        ui.timer(2.0, self.charts_auto_tick)
        self.last_chart_refresh_time = time.monotonic()
        ui.timer(0.1, self._run_deferred_inits)


def build_ui() -> DashboardSession:
    """Create an isolated per-client DashboardSession for each script-mode page load."""
    session = DashboardSession()
    session.mount()
    return session
